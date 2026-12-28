from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
import socket
import shutil
import uuid
from pathlib import Path

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
PROJECT_ID = "123e4567-e89b-12d3-a456-426614174002"
HOST_ID = "123e4567-e89b-12d3-a456-426614174004"
PLACEMENT_ID = "123e4567-e89b-12d3-a456-426614174005"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"
IMAGE_DIGEST = "sha256:" + "a" * 64


def runtime_spec_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 2,
        "resource_id": WORKSPACE_ID,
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
            "volume_ref": f"resource-volume://{WORKSPACE_ID}",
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
            "allowed_ports": [443, 2222],
        },
        "secret_files": [],
        "environment": {
            "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "1800",
        },
        "plugin_environment": {
            "SM_WORKSPACE_PROJECT_ID": PROJECT_ID,
            "SM_WORKSPACE_GIT_REMOTE_URL": (
                "ssh://git@git.panel.example.com:2222/team/repository.git"
            ),
            "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
        },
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
        "resource_id": WORKSPACE_ID,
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
        runtime_spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True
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


def stop_payload(
    *,
    epoch: int = 7,
    lease_id: str = LEASE_ID,
    placement_version: int = 3,
    idempotency_key: str = "agent-stop-0001",
    reason: str = "user_requested",
) -> dict[str, object]:
    return {
        "request_id": str(uuid.uuid4()),
        "idempotency_key": idempotency_key,
        "lease_id": lease_id,
        "resource_id": WORKSPACE_ID,
        "placement_version": placement_version,
        "fencing_epoch": epoch,
        "grace_seconds": 30,
        "reason": reason,
    }


class FakeRuntimeAdapter:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.observation = None
        self.fail_start = False
        self.fail_stop = False
        self.fail_cleanup = False

    async def fence_workspace(self, workspace_id: str, accepted_epoch: int) -> None:
        self.events.append(f"runtime.fence:{accepted_epoch}")
        if self.fail_stop:
            raise RuntimeError("stop failed")
        if self.observation is not None and self.observation.fencing_epoch < accepted_epoch:
            self.observation = None

    async def start(self, plan):
        from workspace_runtime_agent.runtime import RuntimeObservation

        self.events.append(f"runtime.start:{plan.fencing_epoch}")
        if self.fail_start:
            raise RuntimeError("start failed")
        if self.observation is None:
            self.observation = RuntimeObservation(
                workspace_id=plan.workspace_id,
                container_id=f"container-{plan.fencing_epoch}",
                runtime_id=plan.runtime_id,
                fencing_epoch=plan.fencing_epoch,
                placement_version=plan.placement_version,
                spec_sha256=plan.spec_sha256,
                healthy=True,
                managed=True,
                image_cache_hit=True,
            )
        return self.observation

    async def wait_healthy(self, observation) -> None:
        self.events.append(f"runtime.healthy:{observation.fencing_epoch}")
        if not observation.healthy:
            raise RuntimeError("runtime is unhealthy")

    async def stop_workspace(
        self, workspace_id: str, fencing_epoch: int, grace_seconds: int
    ) -> None:
        self.events.append(f"runtime.stop:{fencing_epoch}")
        if self.fail_stop or self.fail_cleanup:
            raise RuntimeError("stop failed")
        if self.observation is not None and self.observation.fencing_epoch <= fencing_epoch:
            self.observation = None

    async def assert_absent(self, workspace_id: str, maximum_epoch: int) -> None:
        self.events.append(f"runtime.absent:{maximum_epoch}")
        if self.observation is not None and self.observation.fencing_epoch <= maximum_epoch:
            raise RuntimeError("runtime still exists")

    async def inspect_workspace(self, workspace_id: str):
        return self.observation


class FakeVolumeController:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.writer_epoch: int | None = None
        self.fail_fence = False
        self.fail_usage = False
        self.fail_report = False
        self.record_usage_events = False
        self.usage_values = {
            "logical_bytes_used": 1024,
            "physical_bytes_used": 4096,
            "inodes_used": 8,
        }
        self.usage_generation = 0
        self.delivered_generation = 0
        self.pending_usage_payload: dict[str, int] | None = None
        self.report_calls: list[tuple[str, int, dict[str, int]]] = []

    async def fence_and_mount(self, spec, fencing_epoch: int):
        from workspace_runtime_agent.runtime import WorkspaceVolumeMount

        self.events.append(f"volume.fence:{fencing_epoch}")
        if self.fail_fence:
            raise RuntimeError("volume fence failed")
        self.writer_epoch = fencing_epoch
        return WorkspaceVolumeMount(
            workspace_id=spec.workspace_id,
            volume_ref=spec.volume.volume_ref,
            host_path=f"/srv/workspaces/{spec.workspace_id}",
            io_device_path="/dev/sda",
            writer_epoch=fencing_epoch,
            cache_hit=False,
        )

    async def release_writer(self, workspace_id: str, fencing_epoch: int) -> None:
        self.events.append(f"volume.release:{fencing_epoch}")
        if self.writer_epoch == fencing_epoch:
            self.writer_epoch = None

    async def release_writer_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> None:
        self.events.append(f"volume.release_through:{maximum_fencing_epoch}")
        if (
            self.writer_epoch is not None
            and self.writer_epoch <= maximum_fencing_epoch
        ):
            self.writer_epoch = None

    async def usage(self, workspace_id: str) -> dict[str, int]:
        if self.fail_usage:
            raise RuntimeError("usage scan failed")
        self.usage_generation += 1
        payload = {
            **self.usage_values,
            "generation": self.usage_generation,
            "measured_at": 1_752_355_200,
        }
        self.pending_usage_payload = payload
        if self.record_usage_events:
            self.events.append(f"volume.usage:{self.usage_generation}")
        return dict(payload)

    async def pending_usage(self, workspace_id: str) -> dict[str, int] | None:
        del workspace_id
        if self.pending_usage_payload is None:
            return None
        if self.delivered_generation >= self.pending_usage_payload["generation"]:
            return None
        return dict(self.pending_usage_payload)

    async def mark_usage_delivered(
        self, workspace_id: str, generation: int
    ) -> bool:
        del workspace_id
        if generation > self.usage_generation:
            raise RuntimeError("usage generation differs")
        if generation < self.usage_generation or generation == self.delivered_generation:
            return False
        self.delivered_generation = generation
        if self.record_usage_events:
            self.events.append(f"volume.delivered:{generation}")
        return True


class FakePlanCompiler:
    def __init__(self) -> None:
        self.git_mirror_paths: list[str | None] = []

    def compile(self, command, mount, secret_mounts=(), ipc_mount=None, git_mirror_path=None):
        from workspace_runtime_agent.runtime import RuntimeLaunchPlan

        self.git_mirror_paths.append(git_mirror_path)

        return RuntimeLaunchPlan(
            workspace_id=command.spec.workspace_id,
            runtime_id=command.lease.runtime_id,
            image_reference=f"code-server@{command.spec.image_digest}",
            fencing_epoch=command.lease.fencing_epoch,
            placement_version=command.lease.placement_version,
            spec_sha256=command.spec_sha256,
            container_name=f"sm-ws-{command.spec.workspace_id}-{command.lease.fencing_epoch}",
            network_name=f"sm-workspace-runtime-{command.spec.workspace_id}",
            argv=("docker", "create"),
            volume_mount=mount,
            secret_mounts=tuple(secret_mounts),
            ipc_mount=ipc_mount,
        )


class FakeSecretController:
    def __init__(self, events):
        self.events = events

    async def materialize(self, command):
        from workspace_runtime_agent.runtime import RuntimeSecretMount

        self.events.append(f"secret.materialize:{command.lease.fencing_epoch}")
        return tuple(
            RuntimeSecretMount(
                host_path=Path(f"/run/workspace-agent/{index}"),
                mount_path=item.mount_path,
                mode=item.mode,
            )
            for index, item in enumerate(command.spec.secret_files)
        )

    async def cleanup(self, workspace_id, fencing_epoch):
        self.events.append(f"secret.cleanup:{fencing_epoch}")

    async def cleanup_through(self, workspace_id, maximum_fencing_epoch):
        self.events.append(f"secret.cleanup_through:{maximum_fencing_epoch}")


class FakeIpcController:
    def __init__(self, events):
        self.events = events
        self.fail_prepare_stop = False
        self.fail_wait_registered = False
        self.fail_send_stop_notice = False

    async def prepare(self, command):
        from workspace_runtime_agent.ipc import RuntimeIpcMount

        self.events.append(f"ipc.prepare:{command.lease.fencing_epoch}")
        return RuntimeIpcMount(
            host_directory=Path(
                f"/run/workspace-runtime-agent/ipc/{command.spec.workspace_id}/"
                f"{command.lease.fencing_epoch}"
            ),
            host_socket=Path(
                f"/run/workspace-runtime-agent/ipc/{command.spec.workspace_id}/"
                f"{command.lease.fencing_epoch}/control.sock"
            ),
        )

    async def wait_registered(
        self,
        *,
        workspace_id,
        lease_id,
        fencing_epoch,
        timeout_seconds,
    ):
        from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

        self.events.append(
            f"ipc.wait_registered:{fencing_epoch}:{timeout_seconds}"
        )
        if self.fail_wait_registered:
            raise RuntimeIpcUnavailable("extension registration timed out")
        return "1.0.0"

    async def cleanup(self, workspace_id, fencing_epoch):
        self.events.append(f"ipc.cleanup:{fencing_epoch}")

    async def cleanup_through(self, workspace_id, maximum_fencing_epoch):
        self.events.append(f"ipc.cleanup_through:{maximum_fencing_epoch}")

    async def prepare_stop(
        self,
        *,
        workspace_id,
        lease_id,
        fencing_epoch,
        reason,
        timeout_seconds,
    ):
        from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

        self.events.append(f"ipc.prepare_stop:{reason}:{timeout_seconds}")
        if self.fail_prepare_stop:
            raise RuntimeIpcUnavailable("extension unavailable")
        return {
            "saved": True,
            "dirty": {"dirty_documents": [], "repositories": []},
        }

    async def send_stop_notice(
        self,
        *,
        workspace_id,
        lease_id,
        fencing_epoch,
        reason,
        countdown_seconds,
        cancellable,
        timeout_seconds=10,
    ):
        from workspace_runtime_agent.ipc import RuntimeIpcUnavailable

        self.events.append(
            f"ipc.stop_notice:{reason}:{countdown_seconds}:{cancellable}"
        )
        if self.fail_send_stop_notice:
            raise RuntimeIpcUnavailable("extension unavailable")
        return {"received": True}


class LifecycleBoundaryClient:
    """Test the lifecycle behind the same typed boundary used by the Agent."""

    def __init__(self, lifecycle):
        self._lifecycle = lifecycle

    async def start(self, value):
        from workspace_runtime_contracts import (
            RuntimeStartCommand,
            parse_runtime_start_command,
        )

        command = (
            value
            if isinstance(value, RuntimeStartCommand)
            else parse_runtime_start_command(value)
        )
        return await self._lifecycle.start(command)

    async def stop(self, value):
        from workspace_runtime_contracts import (
            RuntimeStopCommand,
            parse_runtime_stop_command,
        )

        command = (
            value
            if isinstance(value, RuntimeStopCommand)
            else parse_runtime_stop_command(value)
        )
        return await self._lifecycle.stop(command)

    async def notify_stop_imminent(self, **kwargs):
        return await self._lifecycle.notify_stop_imminent(**kwargs)

    async def ensure_absent(self, value):
        return await self._lifecycle.ensure_absent(value)

    def take_start_failure(self, request_id):
        return self._lifecycle.take_start_failure(request_id)


def manager(
    tmp_path,
    *,
    events=None,
    secrets=None,
    ipcs=None,
    usage_reporter=True,
    missing_ipcs=False,
    record_usage_events=False,
    git_mirror_cache=None,
    compiler=None,
):
    from workspace_runtime_agent.runtime import RuntimeLifecycleManager
    from workspace_runtime_agent.state import AgentStateStore

    event_log = events if events is not None else []
    runtime = FakeRuntimeAdapter(event_log)
    volumes = FakeVolumeController(event_log)
    volumes.record_usage_events = record_usage_events

    async def report_volume_usage(workspace_id, fencing_epoch, usage):
        volumes.report_calls.append((workspace_id, fencing_epoch, dict(usage)))
        if volumes.record_usage_events:
            volumes.events.append(f"volume.report:{usage['generation']}")
        if volumes.fail_report:
            raise RuntimeError("usage report failed")

    plan_compiler = compiler or FakePlanCompiler()
    lifecycle = RuntimeLifecycleManager(
        state=AgentStateStore(tmp_path / "agent.sqlite3"),
        runtime=runtime,
        volumes=volumes,
        compiler=plan_compiler,
        clock=lambda: 1_752_355_200,
        secrets=secrets,
        ipcs=None if missing_ipcs else ipcs or FakeIpcController([]),
        report_volume_usage=report_volume_usage if usage_reporter else None,
        git_mirror_cache=git_mirror_cache,
    )
    return LifecycleBoundaryClient(lifecycle), runtime, volumes, event_log


@pytest.mark.asyncio
async def test_notify_stop_imminent_dispatches_acknowledged_notice(tmp_path):
    """lifecycle 将停止原因映射为可取消标志并返回 ack 结果。"""
    from workspace_runtime_agent.runtime import RuntimeLifecycleManager

    events: list[str] = []
    ipcs = FakeIpcController(events)
    lifecycle, _, _, _ = manager(tmp_path, ipcs=ipcs)

    assert await lifecycle.notify_stop_imminent(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        reason="idle_timeout",
        countdown_seconds=120,
    ) is True
    assert ipcs.events == ["ipc.stop_notice:idle_timeout:120:True"]


@pytest.mark.asyncio
async def test_notify_stop_imminent_tolerates_unavailable_ipc_and_rejects_short_notice(
    tmp_path,
):
    """扩展不可达返回 False，IPC 层拒绝短倒计时异常也不外溢。"""
    from workspace_runtime_agent.ipc import RuntimeIpcError

    events: list[str] = []
    ipcs = FakeIpcController(events)
    ipcs.fail_send_stop_notice = True
    lifecycle, _, _, _ = manager(tmp_path, ipcs=ipcs)
    assert await lifecycle.notify_stop_imminent(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        reason="security_update",
        countdown_seconds=120,
    ) is False

    class InvalidIpc(FakeIpcController):
        async def send_stop_notice(self, **kwargs):
            raise RuntimeIpcError("invalid countdown")

    lifecycle, _, _, _ = manager(
        tmp_path / "invalid",
        ipcs=InvalidIpc([]),
    )
    assert await lifecycle.notify_stop_imminent(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        reason="max_runtime",
        countdown_seconds=119,
    ) is False


def test_lease_loss_fence_builds_a_frozen_stop_command():
    from workspace_runtime_contracts import RuntimeStopCommand
    from workspace_runtime_agent.main import _lease_loss_stop_command
    from workspace_runtime_agent.tunnel import AgentRuntimeBinding

    binding = AgentRuntimeBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id="123e4567-e89b-12d3-a456-426614174008",
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        container_port=3000,
        state="running",
    )

    command = _lease_loss_stop_command(
        binding,
        request_id="123e4567-e89b-12d3-a456-426614174009",
    )

    assert isinstance(command, RuntimeStopCommand)
    assert command.workspace_id == WORKSPACE_ID
    assert command.lease_id == LEASE_ID
    assert command.fencing_epoch == 7
    assert command.placement_version == 3
    assert command.grace_seconds == 0
    assert command.reason == "lease_lost"


@pytest.mark.asyncio
async def test_lifecycle_accepts_the_boundary_parsed_frozen_start_command(tmp_path):
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )

    lifecycle, _, _, _ = manager(tmp_path)
    command = parse_runtime_start_command(start_payload())

    result = await lifecycle.start(command)

    assert result.state == "running"


@pytest.mark.asyncio
async def test_lifecycle_reports_bounded_real_startup_and_cache_observations(tmp_path):
    lifecycle, _, _, _ = manager(tmp_path, ipcs=FakeIpcController([]))

    result = await lifecycle.start(start_payload())

    assert {item.phase for item in result.startup_observations} == {
        "volume_mount",
        "volume_scan",
        "container",
        "extension",
    }
    assert all(item.duration_seconds >= 0 for item in result.startup_observations)
    assert {(item.cache_kind, item.result) for item in result.cache_observations} == {
        ("image", "hit"),
        ("volume", "miss"),
    }


@pytest.mark.asyncio
async def test_lifecycle_uses_repository_scoped_git_mirror_before_runtime_start(tmp_path):
    """R48：镜像按 code repository UUID 解析，并作为只读运行时输入观测。"""
    from workspace_runtime_agent.git_mirror import FakeMirrorCache

    repository_id = "123e4567-e89b-12d3-a456-426614174099"
    mirror = FakeMirrorCache(hit=True, local_path="/srv/agent/git-mirror/repository")
    compiler = FakePlanCompiler()
    lifecycle, _, _, _ = manager(
        tmp_path,
        secrets=FakeSecretController([]),
        git_mirror_cache=mirror,
        compiler=compiler,
    )
    spec = runtime_spec_payload(
        secret_files=[
            {
                "secret_ref": "plugin-secret://training-workspace/git/private-key",
                "mount_path": "/run/secrets/workspace-git/id_ed25519",
                "mode": 0o400,
            },
            {
                "secret_ref": "plugin-secret://training-workspace/git/known-hosts",
                "mount_path": "/run/secrets/workspace-git/known_hosts",
                "mode": 0o400,
            },
        ],
        plugin_environment={
            "SM_WORKSPACE_GIT_REPOSITORY_ID": repository_id,
            "SM_WORKSPACE_GIT_REMOTE_URL": "ssh://git@git.panel.example.com:2222/team/repository.git",
            "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
            "SM_WORKSPACE_GIT_CHECKOUT_COMMIT": "a" * 40,
        },
    )

    result = await lifecycle.start(start_payload(spec=spec))

    assert mirror.calls == [{
        "code_repository_id": repository_id,
        "commit_sha": "a" * 40,
        "clone_url": "ssh://git@git.panel.example.com:2222/team/repository.git",
        "ssh_private_key_path": "/run/workspace-agent/0",
        "ssh_known_hosts_path": "/run/workspace-agent/1",
        "verify_write": "True",
    }]
    assert compiler.git_mirror_paths == ["/srv/agent/git-mirror/repository"]
    assert {(item.cache_kind, item.result) for item in result.cache_observations} == {
        ("image", "hit"),
        ("volume", "miss"),
        ("git_mirror", "hit"),
    }


@pytest.mark.asyncio
async def test_lifecycle_skips_git_mirror_for_a_legitimate_empty_repository(tmp_path):
    """空仓库尚无固定 object，必须走首次提交路径而不是伪造 cache key。"""
    from workspace_runtime_agent.git_mirror import FakeMirrorCache

    mirror = FakeMirrorCache(hit=True, local_path="/srv/agent/git-mirror/repository")
    compiler = FakePlanCompiler()
    lifecycle, _, _, _ = manager(
        tmp_path,
        git_mirror_cache=mirror,
        compiler=compiler,
    )
    spec = runtime_spec_payload(
        plugin_environment={
            "SM_WORKSPACE_GIT_REPOSITORY_ID": "123e4567-e89b-12d3-a456-426614174099",
            "SM_WORKSPACE_GIT_REMOTE_URL": "ssh://git@git.panel.example.com:2222/team/repository.git",
            "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
        },
    )

    result = await lifecycle.start(start_payload(spec=spec))

    assert mirror.calls == []
    assert compiler.git_mirror_paths == [None]
    assert {(item.cache_kind, item.result) for item in result.cache_observations} == {
        ("image", "hit"),
        ("volume", "miss"),
    }


@pytest.mark.asyncio
async def test_image_miss_cache_observation_reports_downloaded_and_total_bytes(tmp_path):
    """R48：镜像 miss 时 cache observation 附带下载字节，便于前端展示进度。"""
    lifecycle, runtime, _, _ = manager(tmp_path, ipcs=FakeIpcController([]))
    # FakeRuntimeAdapter.start 默认返回 image_cache_hit=True；此处改为 miss
    # 并填充拉取字节，模拟 docker create 触发拉取后的镜像大小复检。
    from workspace_runtime_agent.runtime import RuntimeObservation

    runtime.observation = RuntimeObservation(
        workspace_id=WORKSPACE_ID,
        container_id="container-miss",
        runtime_id="runtime-0007",
        fencing_epoch=7,
        placement_version=3,
        spec_sha256=hashlib.sha256(
            json.dumps(
                runtime_spec_payload(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode()
        ).hexdigest(),
        healthy=True,
        managed=True,
        image_cache_hit=False,
        image_downloaded_bytes=482_684_928,
        image_total_bytes=482_684_928,
    )

    result = await lifecycle.start(start_payload())

    image_observation = next(
        item for item in result.cache_observations if item.cache_kind == "image"
    )
    assert image_observation.result == "miss"
    assert image_observation.downloaded_bytes == 482_684_928
    assert image_observation.total_bytes == 482_684_928
    assert image_observation.to_dict() == {
        "cache_kind": "image",
        "result": "miss",
        "downloaded_bytes": 482_684_928,
        "total_bytes": 482_684_928,
    }
    # hit 的 volume observation 不附带字节字段
    volume_observation = next(
        item for item in result.cache_observations if item.cache_kind == "volume"
    )
    assert volume_observation.downloaded_bytes is None
    assert volume_observation.total_bytes is None


@pytest.mark.asyncio
async def test_extension_readiness_does_not_block_first_ide_access(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    events: list[str] = []
    ipcs = FakeIpcController(events)
    ipcs.fail_wait_registered = True
    lifecycle, runtime, volumes, _ = manager(
        tmp_path,
        events=events,
        ipcs=ipcs,
    )
    payload = start_payload()

    result = await lifecycle.start(payload)

    assert result.state == "running"
    assert runtime.observation is not None
    assert volumes.writer_epoch == 7
    assert "ipc.wait_registered:7:30" not in events
    assert "ipc.cleanup:7" not in events
    assert {item.phase for item in result.startup_observations} == {
        "volume_mount",
        "volume_scan",
        "container",
        "extension",
    }
    assert AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID).state == "running"
    assert lifecycle.take_start_failure(payload["request_id"]) is None


@pytest.mark.asyncio
async def test_start_reports_and_confirms_usage_before_runtime_creation(tmp_path):
    lifecycle, _runtime, volumes, events = manager(
        tmp_path,
        record_usage_events=True,
    )

    result = await lifecycle.start(start_payload())

    assert result.state == "running"
    assert events == [
        "runtime.fence:7",
        "runtime.absent:6",
        "volume.fence:7",
        "volume.usage:1",
        "volume.report:1",
        "volume.delivered:1",
        "runtime.start:7",
        "runtime.healthy:7",
    ]
    assert volumes.report_calls == [(
        WORKSPACE_ID,
        7,
        {
            "logical_bytes_used": 1024,
            "physical_bytes_used": 4096,
            "inodes_used": 8,
            "generation": 1,
            "measured_at": 1_752_355_200,
        },
    )]


@pytest.mark.asyncio
async def test_start_fails_closed_when_usage_cannot_be_reported(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, events = manager(
        tmp_path,
        record_usage_events=True,
    )
    volumes.fail_report = True
    payload = start_payload()

    with pytest.raises(RuntimeError, match="usage report failed"):
        await lifecycle.start(payload)

    assert not any(item.startswith("runtime.start") for item in events)
    assert volumes.pending_usage_payload is not None
    assert volumes.delivered_generation == 0
    assert volumes.writer_epoch is None
    assert runtime.observation is None
    assert AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID).state == "failed"
    failure = lifecycle.take_start_failure(payload["request_id"])
    assert failure is not None
    assert failure.failed_phase == "volume_scan"
    assert failure.error_type == "internal"
    assert failure.rollback_result == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage_overrides",
    [
        {"logical_bytes_used": 20 * 1024**3},
        {"logical_bytes_used": 20 * 1024**3 + 1},
        {"inodes_used": 500_000},
        {"inodes_used": 500_001},
    ],
)
async def test_start_rejects_logical_or_inode_overage_before_runtime_creation(
    tmp_path,
    usage_overrides,
):
    from workspace_runtime_agent.runtime import RuntimePolicyError

    lifecycle, runtime, volumes, events = manager(tmp_path)
    volumes.usage_values.update(usage_overrides)

    with pytest.raises(RuntimePolicyError, match="storage limit exceeded"):
        await lifecycle.start(start_payload())

    assert volumes.delivered_generation == 1
    assert len(volumes.report_calls) == 1
    assert not any(item.startswith("runtime.start") for item in events)
    assert volumes.writer_epoch is None
    assert runtime.observation is None


@pytest.mark.asyncio
async def test_start_without_usage_reporter_is_fail_closed(tmp_path):
    from workspace_runtime_agent.runtime import RuntimePolicyError

    lifecycle, runtime, volumes, events = manager(
        tmp_path,
        usage_reporter=False,
    )

    with pytest.raises(RuntimePolicyError, match="reporting is unavailable"):
        await lifecycle.start(start_payload())

    assert not any(item.startswith("runtime.start") for item in events)
    assert volumes.writer_epoch is None
    assert runtime.observation is None


@pytest.mark.asyncio
async def test_start_is_idempotent_and_state_survives_agent_restart(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, events = manager(tmp_path)
    payload = start_payload()

    first = await lifecycle.start(payload)
    repeated = await lifecycle.start(payload)

    assert first.state == "running"
    assert first.reused is False
    assert repeated.reused is True
    assert events.count("runtime.start:7") == 1
    assert volumes.writer_epoch == 7
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.highest_fencing_epoch == 7
    assert record.state == "running"
    assert record.container_id == "container-7"


@pytest.mark.asyncio
async def test_running_runtime_persists_matching_lease_renewal_for_restart(tmp_path):
    from workspace_runtime_agent.state import AgentStateConflict, AgentStateStore

    lifecycle, _, _, _ = manager(tmp_path)
    payload = start_payload()
    await lifecycle.start(payload)
    state = AgentStateStore(tmp_path / "agent.sqlite3")

    renewed = state.renew_lease(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        expires_at=1_752_355_560,
        now=1_752_355_300,
    )

    assert renewed.lease_expires_at == 1_752_355_560
    assert state.list_recoverable_runtimes(now=1_752_355_400) == (renewed,)
    assert state.renew_lease(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        expires_at=1_752_355_560,
        now=1_752_355_400,
    ) == renewed
    with pytest.raises(AgentStateConflict, match="regressed"):
        state.renew_lease(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            expires_at=1_752_355_500,
            now=1_752_355_400,
        )


@pytest.mark.asyncio
async def test_lower_epoch_and_changed_idempotent_payload_are_rejected(tmp_path):
    from workspace_runtime_agent.state import AgentIdempotencyConflict, StaleAgentCommand

    lifecycle, _, _, _ = manager(tmp_path)
    payload = start_payload()
    await lifecycle.start(payload)

    with pytest.raises(StaleAgentCommand):
        await lifecycle.start(
            start_payload(
                epoch=6,
                lease_id="123e4567-e89b-12d3-a456-426614174020",
                idempotency_key="agent-start-stale",
            )
        )
    changed = start_payload(idempotency_key=payload["idempotency_key"])
    changed["request_id"] = payload["request_id"]
    changed["spec"]["resources"]["cpu_millicores"] = 1000
    canonical = json.dumps(
        changed["spec"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    changed["spec_sha256"] = hashlib.sha256(canonical).hexdigest()
    with pytest.raises(AgentIdempotencyConflict):
        await lifecycle.start(changed)


@pytest.mark.asyncio
async def test_higher_epoch_fences_runtime_then_volume_before_start(tmp_path):
    lifecycle, runtime, volumes, events = manager(tmp_path)
    await lifecycle.start(start_payload())
    events.clear()
    next_lease = "123e4567-e89b-12d3-a456-426614174021"

    result = await lifecycle.start(
        start_payload(
            epoch=8,
            lease_id=next_lease,
            placement_version=4,
            idempotency_key="agent-start-epoch-0008",
        )
    )

    assert result.fencing_epoch == 8
    assert events == [
        "runtime.fence:8",
        "runtime.absent:7",
        "volume.fence:8",
        "runtime.start:8",
        "runtime.healthy:8",
    ]
    assert runtime.observation.fencing_epoch == 8
    assert volumes.writer_epoch == 8


@pytest.mark.asyncio
async def test_start_failure_cleans_runtime_and_writer_but_keeps_epoch_fenced(tmp_path):
    from workspace_runtime_agent.state import AgentOperationFailed, AgentStateStore

    lifecycle, runtime, volumes, events = manager(tmp_path)
    runtime.fail_start = True
    payload = start_payload()

    with pytest.raises(RuntimeError, match="start failed"):
        await lifecycle.start(payload)

    assert events[-3:] == ["runtime.stop:7", "runtime.absent:7", "volume.release:7"]
    assert volumes.writer_epoch is None
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.highest_fencing_epoch == 7
    assert record.state == "failed"
    with pytest.raises(AgentOperationFailed, match="failed"):
        await lifecycle.start(payload)
    assert events.count("runtime.start:7") == 1


@pytest.mark.asyncio
async def test_stop_confirms_absent_before_releasing_writer_and_is_idempotent(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, events = manager(tmp_path)
    await lifecycle.start(start_payload())
    events.clear()
    payload = stop_payload()

    first = await lifecycle.stop(payload)
    repeated = await lifecycle.stop(payload)

    assert first.state == "stopped"
    assert first.reused is False
    assert repeated.reused is True
    assert events == ["runtime.stop:7", "runtime.absent:7", "volume.release:7"]
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.state == "stopped"
    assert record.container_id is None
    assert record.highest_fencing_epoch == 7


@pytest.mark.asyncio
async def test_stop_usage_report_failure_keeps_pending_fact_without_stranding_writer(
    tmp_path,
):
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, _events = manager(tmp_path)
    await lifecycle.start(start_payload())
    volumes.fail_report = True

    result = await lifecycle.stop(stop_payload())

    assert result.state == "stopped"
    assert runtime.observation is None
    assert volumes.writer_epoch is None
    assert volumes.pending_usage_payload is not None
    assert volumes.pending_usage_payload["generation"] == 2
    assert volumes.delivered_generation == 1
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.state == "stopped"

    async def report(workspace_id, fencing_epoch, usage):
        volumes.report_calls.append((workspace_id, fencing_epoch, dict(usage)))

    from workspace_runtime_agent.main import _deliver_volume_usage_once

    delivered, failed = await _deliver_volume_usage_once(
        state_store=AgentStateStore(tmp_path / "agent.sqlite3"),
        volume_controller=volumes,
        report_volume_usage=report,
    )

    assert (delivered, failed) == (1, 0)
    assert volumes.usage_generation == 2
    assert volumes.delivered_generation == 2


@pytest.mark.asyncio
async def test_stop_bounds_slow_usage_report_without_stranding_writer(
    tmp_path,
    monkeypatch,
):
    """停止请求不能被可重试的控制面用量上报长期占用。"""
    from workspace_runtime_agent.runtime import RuntimeLifecycleManager
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, _events = manager(tmp_path)
    await lifecycle.start(start_payload())
    report_started = asyncio.Event()

    async def slow_report(_workspace_id, _fencing_epoch, _usage):
        report_started.set()
        await asyncio.Event().wait()

    lifecycle._lifecycle._report_volume_usage = slow_report
    monkeypatch.setattr(
        RuntimeLifecycleManager,
        "_STOP_VOLUME_USAGE_REPORT_TIMEOUT_SECONDS",
        0.01,
    )

    result = await asyncio.wait_for(lifecycle.stop(stop_payload()), timeout=1)

    assert report_started.is_set()
    assert result.state == "stopped"
    assert runtime.observation is None
    assert volumes.writer_epoch is None
    assert volumes.pending_usage_payload is not None
    assert volumes.delivered_generation == 1
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.state == "stopped"


@pytest.mark.asyncio
async def test_periodic_usage_scans_running_but_skips_stopped_without_pending(tmp_path):
    from workspace_runtime_agent.main import _deliver_volume_usage_once
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, _runtime, volumes, _events = manager(tmp_path)
    await lifecycle.start(start_payload())
    state = AgentStateStore(tmp_path / "agent.sqlite3")

    async def report(workspace_id, fencing_epoch, usage):
        volumes.report_calls.append((workspace_id, fencing_epoch, dict(usage)))

    assert await _deliver_volume_usage_once(
        state_store=state,
        volume_controller=volumes,
        report_volume_usage=report,
    ) == (1, 0)
    assert volumes.usage_generation == 2
    assert volumes.delivered_generation == 2

    await lifecycle.stop(stop_payload())
    generation_after_stop = volumes.usage_generation
    reports_after_stop = len(volumes.report_calls)

    assert await _deliver_volume_usage_once(
        state_store=state,
        volume_controller=volumes,
        report_volume_usage=report,
    ) == (0, 0)
    assert volumes.usage_generation == generation_after_stop
    assert len(volumes.report_calls) == reports_after_stop


@pytest.mark.asyncio
async def test_stop_failure_keeps_writer_and_does_not_report_stopped(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, events = manager(tmp_path)
    await lifecycle.start(start_payload())
    events.clear()
    runtime.fail_stop = True
    payload = stop_payload()

    with pytest.raises(RuntimeError, match="stop failed"):
        await lifecycle.stop(payload)

    assert not any(item.startswith("volume.release") for item in events)
    assert volumes.writer_epoch == 7
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.state == "stopping"

    runtime.fail_stop = False
    recovered = await lifecycle.stop(payload)
    assert recovered.state == "stopped"
    assert recovered.reused is False
    assert volumes.writer_epoch is None


@pytest.mark.asyncio
async def test_ensure_absent_cleans_all_runtime_facts_and_rejects_newer_epoch(
    tmp_path,
):
    from workspace_runtime_agent.state import AgentStateConflict, AgentStateStore

    events = []
    secrets = FakeSecretController(events)
    ipcs = FakeIpcController(events)
    lifecycle, _runtime, volumes, _ = manager(
        tmp_path,
        events=events,
        secrets=secrets,
        ipcs=ipcs,
    )
    await lifecycle.start(start_payload())
    events.clear()
    command = {
        "schema_version": 1,
        "request_id": "123e4567-e89b-12d3-a456-426614174071",
        "resource_id": WORKSPACE_ID,
        "lease_id": LEASE_ID,
        "maximum_fencing_epoch": 7,
        "placement_version": 3,
        "reason": "lease_expired",
    }

    result = await lifecycle.ensure_absent(command)

    assert result == {
        "workspace_id": WORKSPACE_ID,
        "maximum_fencing_epoch": 7,
        "absent": True,
    }
    assert events == [
        "runtime.stop:7",
        "runtime.absent:7",
        "secret.cleanup_through:7",
        "ipc.cleanup_through:7",
        "volume.release_through:7",
    ]
    assert volumes.writer_epoch is None
    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.state == "failed"
    assert record.container_id is None
    assert record.writer_epoch is None

    await lifecycle.start(
        start_payload(
            epoch=8,
            lease_id="123e4567-e89b-12d3-a456-426614174028",
            placement_version=4,
            idempotency_key="agent-start-after-absence-0008",
        )
    )
    events.clear()
    with pytest.raises(AgentStateConflict, match="older"):
        await lifecycle.ensure_absent(command)
    assert events == []


@pytest.mark.asyncio
async def test_start_cleanup_failure_preserves_writer_fact_and_original_error(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, _ = manager(tmp_path)
    runtime.fail_start = True
    runtime.fail_cleanup = True

    with pytest.raises(RuntimeError, match="start failed"):
        await lifecycle.start(start_payload())

    record = AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID)
    assert record.state == "failed"
    assert record.writer_epoch == 7
    assert volumes.writer_epoch == 7


@pytest.mark.asyncio
async def test_pending_start_resumes_after_agent_manager_restart(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.state import AgentStateStore

    payload = start_payload()
    state = AgentStateStore(tmp_path / "agent.sqlite3")
    state.begin_start(
        parse_runtime_start_command(payload),
        now=1_752_355_200,
    )
    lifecycle, runtime, _, events = manager(tmp_path)

    result = await lifecycle.start(payload)

    assert result.state == "running"
    assert result.reused is False
    assert events.count("runtime.start:7") == 1
    assert runtime.observation.fencing_epoch == 7


@pytest.mark.asyncio
async def test_higher_epoch_rejects_same_lease_or_placement_regression(tmp_path):
    from workspace_runtime_agent.state import AgentStateConflict

    lifecycle, _, _, _ = manager(tmp_path)
    await lifecycle.start(start_payload())

    with pytest.raises(AgentStateConflict, match="lease"):
        await lifecycle.start(
            start_payload(
                epoch=8,
                lease_id=LEASE_ID,
                placement_version=4,
                idempotency_key="agent-start-same-lease",
            )
        )
    with pytest.raises(AgentStateConflict, match="placement"):
        await lifecycle.start(
            start_payload(
                epoch=8,
                lease_id="123e4567-e89b-12d3-a456-426614174025",
                placement_version=2,
                idempotency_key="agent-start-old-placement",
            )
        )


@pytest.mark.asyncio
async def test_expired_start_lease_is_rejected_before_durable_acceptance(tmp_path):
    from workspace_runtime_agent.state import AgentStateConflict, AgentStateStore

    lifecycle, _, _, _ = manager(tmp_path)
    payload = start_payload()
    payload["lease"]["issued_at"] = 1_752_354_000
    payload["lease"]["renewed_at"] = 1_752_354_000
    payload["lease"]["expires_at"] = 1_752_355_199

    with pytest.raises(AgentStateConflict, match="expired"):
        await lifecycle.start(payload)
    assert AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID) is None


def test_agent_state_rejects_future_schema_before_mutating_database(tmp_path):
    from workspace_runtime_agent.state import AgentStateError, AgentStateStore

    database = tmp_path / "agent.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        """
        CREATE TABLE agent_schema_metadata (
            schema_name TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        "INSERT INTO agent_schema_metadata VALUES ('workspace_runtime_agent', 99)"
    )
    connection.commit()
    connection.close()

    with pytest.raises(AgentStateError, match="newer"):
        AgentStateStore(database)

    connection = sqlite3.connect(database)
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    connection.close()
    assert tables == {"agent_schema_metadata"}


def test_agent_state_migrates_v1_stop_operations_without_losing_rows(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    database = tmp_path / "agent-v1.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE agent_schema_metadata (
            schema_name TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL
        );
        INSERT INTO agent_schema_metadata VALUES ('workspace_runtime_agent', 1);
        CREATE TABLE agent_operations (
            idempotency_key TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            request_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            lease_id TEXT NOT NULL,
            fencing_epoch INTEGER NOT NULL,
            placement_version INTEGER NOT NULL,
            spec_sha256 TEXT,
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        INSERT INTO agent_operations VALUES (
            'legacy-stop-0001', 'stop',
            '123e4567-e89b-12d3-a456-426614174010',
            '123e4567-e89b-12d3-a456-426614174001',
            '123e4567-e89b-12d3-a456-426614174002',
            7, 3, NULL, 'succeeded', 1, 2
        );
        """
    )
    connection.commit()
    connection.close()

    AgentStateStore(database)

    connection = sqlite3.connect(database)
    version = connection.execute(
        "SELECT schema_version FROM agent_schema_metadata"
    ).fetchone()[0]
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(agent_operations)")
    }
    row = connection.execute(
        """
        SELECT status, forced_with_unsaved_risk FROM agent_operations
        WHERE idempotency_key = 'legacy-stop-0001'
        """
    ).fetchone()
    connection.close()
    assert version == 3
    assert "forced_with_unsaved_risk" in columns
    assert row == ("succeeded", 0)


def test_agent_state_v2_runtime_rows_are_not_recovered_without_lease_metadata(tmp_path):
    from workspace_runtime_agent.state import AgentStateStore

    database = tmp_path / "agent-v2.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE agent_schema_metadata (
            schema_name TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL
        );
        INSERT INTO agent_schema_metadata VALUES ('workspace_runtime_agent', 2);
        CREATE TABLE agent_runtime_state (
            workspace_id TEXT PRIMARY KEY,
            highest_fencing_epoch INTEGER NOT NULL,
            lease_id TEXT NOT NULL,
            placement_version INTEGER NOT NULL,
            spec_sha256 TEXT NOT NULL,
            runtime_id TEXT NOT NULL,
            state TEXT NOT NULL,
            container_id TEXT,
            writer_epoch INTEGER,
            updated_at INTEGER NOT NULL
        );
        INSERT INTO agent_runtime_state VALUES (
            '123e4567-e89b-12d3-a456-426614174001',
            7,
            '123e4567-e89b-12d3-a456-426614174002',
            3, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            'runtime-0007', 'running',
            'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
            7, 1752355200
        );
        """
    )
    connection.commit()
    connection.close()

    store = AgentStateStore(database)

    assert store.get(WORKSPACE_ID).lease_expires_at == 0
    assert store.get(WORKSPACE_ID).storage_mode == ""
    assert store.list_recoverable_runtimes(now=1_752_355_200) == ()


@pytest.mark.asyncio
async def test_concurrent_same_workspace_start_has_one_runtime_side_effect(tmp_path):
    import asyncio

    lifecycle, _, _, events = manager(tmp_path)
    payload = start_payload()

    first, second = await asyncio.gather(
        lifecycle.start(payload), lifecycle.start(payload)
    )

    assert sorted((first.reused, second.reused)) == [False, True]
    assert events.count("runtime.start:7") == 1


@pytest.mark.asyncio
async def test_unhealthy_runtime_observation_is_rejected_and_cleaned(tmp_path):
    lifecycle, runtime, volumes, events = manager(tmp_path)
    original_start = runtime.start

    async def unhealthy_start(plan):
        observation = await original_start(plan)
        return type(observation)(
            workspace_id=observation.workspace_id,
            container_id=observation.container_id,
            runtime_id=observation.runtime_id,
            fencing_epoch=observation.fencing_epoch,
            placement_version=observation.placement_version,
            spec_sha256=observation.spec_sha256,
            healthy=False,
            managed=True,
        )

    runtime.start = unhealthy_start

    with pytest.raises(RuntimeError, match="unhealthy"):
        await lifecycle.start(start_payload())

    assert events[-3:] == ["runtime.stop:7", "runtime.absent:7", "volume.release:7"]
    assert volumes.writer_epoch is None


@pytest.mark.asyncio
async def test_cancelled_start_still_cleans_runtime_writer_and_durable_state(tmp_path):
    import asyncio

    from workspace_runtime_agent.state import AgentStateStore

    lifecycle, runtime, volumes, events = manager(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_start(plan):
        entered.set()
        await release.wait()

    runtime.start = blocked_start
    task = asyncio.create_task(lifecycle.start(start_payload()))
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert events[-3:] == ["runtime.stop:7", "runtime.absent:7", "volume.release:7"]
    assert volumes.writer_epoch is None
    assert AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID).state == "failed"


def test_docker_plan_uses_immutable_image_and_hardened_explicit_argv(tmp_path):
    from dataclasses import replace
    import shutil
    import socket

    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.ipc import RuntimeIpcMount
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    command = parse_runtime_start_command(start_payload())
    ipc_root = Path("/tmp") / f"smipc-plan-{uuid.uuid4().hex[:12]}"
    ipc_directory = ipc_root / WORKSPACE_ID / "7"
    ipc_directory.mkdir(parents=True)
    ipc_socket_path = ipc_directory / "control.sock"
    ipc_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    ipc_socket.bind(str(ipc_socket_path))
    policy = AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
        ipc_root=str(ipc_root),
        ipc_volume_name="tenon_workspace_runtime_ipc",
        require_ipc=True,
    )
    compiler = DockerRuntimePlanCompiler(policy)
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="/dev/sda",
        writer_epoch=7,
    )

    try:
        plan = compiler.compile(
            command,
            mount,
            ipc_mount=RuntimeIpcMount(
                host_directory=ipc_directory,
                host_socket=ipc_socket_path,
            ),
        )
        trust_enabled_plan = DockerRuntimePlanCompiler(
            replace(policy, workspace_trust_enabled=True)
        ).compile(command, mount, ipc_mount=RuntimeIpcMount(
            host_directory=ipc_directory, host_socket=ipc_socket_path
        ))
    finally:
        ipc_socket.close()
        shutil.rmtree(ipc_root, ignore_errors=True)

    argv = plan.argv
    cache = next(arg for arg in argv if arg.startswith("/var/cache/tenon-build:"))
    assert cache == (
        "/var/cache/tenon-build:rw,noexec,nosuid,nodev,size=536870912,"
        "uid=1000,gid=1000,mode=0700"
    )
    for key in ("PIP_CACHE_DIR", "UV_CACHE_DIR", "NPM_CONFIG_CACHE", "YARN_CACHE_FOLDER",
                "GOCACHE", "CCACHE_DIR"):
        assert any(arg.startswith(key + "=/var/cache/tenon-build/") for arg in argv)
    assert not any("tenon-build" in arg for arg in plan.egress_proxy_argv)
    assert argv.count("VSCODE_OPTIONS=--disable-workspace-trust") == 1
    assert not any(item.startswith("VSCODE_OPTIONS=") for item in trust_enabled_plan.argv)
    flag_index = argv.index("VSCODE_OPTIONS=--disable-workspace-trust")
    assert argv[flag_index - 1] == "--env"
    assert argv[:flag_index - 1] + argv[flag_index + 1:] == trust_enabled_plan.argv
    assert argv[0:2] == ("/usr/bin/docker", "create")
    assert f"registry.internal/code-server@{IMAGE_DIGEST}" == argv[-1]
    assert "--read-only" in argv
    assert plan.memory_high_bytes == 3 * 1024**3
    assert argv[argv.index("--memory-reservation") + 1] == str(
        plan.memory_high_bytes
    )
    assert ("--cap-drop", "ALL") == argv[argv.index("--cap-drop") : argv.index("--cap-drop") + 2]
    assert "no-new-privileges" in argv
    assert "fsize=4294967296:4294967296" in argv
    # nproc（RLIMIT_NPROC）按宿主真实 UID 全机计数，会误伤容器启动，
    # 进程上限改由 --pids-limit（cgroup pids 控制器）承载。
    assert "nofile=4096:4096" in argv
    assert not any(str(item).startswith("nproc=") for item in argv)
    assert argv[argv.index("--pids-limit") + 1] == "496"
    assert "core=0:0" in argv
    assert "memlock=0:0" in argv
    assert f"/dev/sda:{100 * 1024**2}" in argv
    assert f"/dev/sda:{50 * 1024**2}" in argv
    assert "/dev/sda:5000" in argv
    assert "/dev/sda:2500" in argv
    assert "--privileged" not in argv
    assert "--device" not in argv
    assert "/var/run/docker.sock" not in " ".join(argv)
    assert (
        "type=volume,src=tenon_workspace_runtime_ipc,"
        f"dst=/run/tenon,readonly,volume-subpath={WORKSPACE_ID}/7"
    ) in argv
    assert not any(
        item.startswith("type=bind") and "control.sock" in item
        for item in argv
    )
    assert "--network" in argv
    assert f"sm-workspace-runtime-{WORKSPACE_ID}" in argv
    assert "--publish" not in argv
    assert "sm.runtime.container_port=3000" in argv
    assert (
        "SM_WORKSPACE_GIT_REMOTE_URL="
        "ssh://git@git.panel.example.com:2222/team/repository.git"
    ) in argv
    assert "SM_RUNTIME_IDLE_TIMEOUT_SECONDS=1800" in argv
    assert f"SM_WORKSPACE_PROJECT_ID={PROJECT_ID}" in argv
    assert f"SM_WORKSPACE_ID={WORKSPACE_ID}" in argv
    assert f"SM_WORKSPACE_LEASE_ID={LEASE_ID}" in argv
    assert "SM_WORKSPACE_FENCING_EPOCH=7" in argv
    assert "SM_WORKSPACE_IPC_SOCKET=/run/tenon/control.sock" in argv
    bind_mounts = tuple(
        argv[index + 1]
        for index, item in enumerate(argv[:-1])
        if item == "--mount" and argv[index + 1].startswith("type=bind,")
    )
    assert not any(value.endswith(",rw") for value in bind_mounts)
    assert (
        f"type=bind,src=/srv/workspaces/{WORKSPACE_ID}/project,"
        "dst=/workspace/project"
    ) in bind_mounts
    assert not any(str(ipc_directory) in item for item in argv)
    assert "HTTPS_PROXY=http://sm-egress-proxy:3128" in argv
    assert "HTTP_PROXY=http://sm-egress-proxy:3128" in argv
    assert "NO_PROXY=127.0.0.1,localhost" in argv
    assert plan.egress_proxy_name == f"sm-egress-{WORKSPACE_ID}-7"
    assert plan.egress_proxy_argv[0:2] == ("/usr/bin/docker", "create")
    assert "sm.workspace.egress_proxy=true" in plan.egress_proxy_argv
    assert "SM_EGRESS_ALLOWED_HOSTS=git.panel.example.com,panel.example.com" in plan.egress_proxy_argv
    assert "SM_EGRESS_ALLOWED_PORTS=443,2222" in plan.egress_proxy_argv
    assert "SM_EGRESS_RAW_CONNECT_TARGETS=git.panel.example.com:2222" in (
        plan.egress_proxy_argv
    )
    assert "SM_EGRESS_BPS=20971520" in plan.egress_proxy_argv
    assert "SM_EGRESS_MAX_CONNECTIONS=256" in plan.egress_proxy_argv
    assert "127.0.0.1::3000" in plan.egress_proxy_argv
    assert (
        f"SM_INGRESS_TARGET_HOST=sm-ws-{WORKSPACE_ID}-7"
        in plan.egress_proxy_argv
    )
    assert "SM_INGRESS_TARGET_PORT=3000" in plan.egress_proxy_argv
    assert "SM_INGRESS_LISTEN_PORT=3000" in plan.egress_proxy_argv
    assert not any("latest" in item for item in argv)


@pytest.mark.parametrize("field", ["environment", "plugin_environment"])
def test_workspace_vscode_options_cannot_be_supplied_by_runtime_spec(field):
    from workspace_runtime_contracts import parse_runtime_start_command

    spec = runtime_spec_payload()
    spec[field]["VSCODE_OPTIONS"] = "--disable-extension tenon.tenon-workspace-control"
    with pytest.raises(ValueError):
        parse_runtime_start_command(start_payload(spec=spec))


def test_git_ssh_broker_template_never_mounts_agent_ssh_keys_or_raw_connect(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.ipc import RuntimeIpcMount
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy, DockerRuntimePlanCompiler, RuntimePolicyError, RuntimeSecretMount, WorkspaceVolumeMount,
    )

    mount_paths = ("/run/secrets/workspace-git/id_ed25519", "/run/secrets/workspace-git/known_hosts",
                   "/run/secrets/workspace-capability")
    spec = runtime_spec_payload(secret_files=[
        {"secret_ref": f"plugin-secret://training-workspace/test/secret-{index}",
         "mount_path": path, "mode": 0o400} for index, path in enumerate(mount_paths)
    ])
    spec["plugin_environment"]["SM_WORKSPACE_GIT_SSH_BROKER"] = "1"
    command = parse_runtime_start_command(start_payload(spec=spec))
    secret_root = tmp_path / "runtime-secrets"
    secret_dir = secret_root / WORKSPACE_ID / "7"
    secret_dir.mkdir(parents=True)
    secrets = []
    for index, destination in enumerate(mount_paths):
        host = secret_dir / f"secret-{index:04d}"
        host.write_text("synthetic secret")
        host.chmod(0o400)
        secrets.append(RuntimeSecretMount(host, destination, 0o400))
    ipc_root = Path("/tmp") / f"smssh-{uuid.uuid4().hex[:8]}"
    ipc_dir = ipc_root / WORKSPACE_ID / "7"
    ipc_dir.mkdir(parents=True)
    socket_path = ipc_dir / "control.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    try:
        compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker", image_references=((IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),),
            network_name="sm-workspace-runtime", secret_root=str(secret_root),
            ipc_root=str(ipc_root), ipc_volume_name="tenon_workspace_runtime_ipc",
        ))
        volume = WorkspaceVolumeMount(WORKSPACE_ID, f"resource-volume://{WORKSPACE_ID}",
                                      f"/srv/workspaces/{WORKSPACE_ID}", "/dev/sda", 7)
        with pytest.raises(RuntimePolicyError, match="Git SSH broker requires Runtime IPC"):
            compiler.compile(command, volume, tuple(secrets))
        plan = compiler.compile(command, volume, tuple(secrets),
                                ipc_mount=RuntimeIpcMount(host_directory=ipc_dir, host_socket=socket_path))
    finally:
        listener.close()
        shutil.rmtree(ipc_root, ignore_errors=True)
    assert not any(any(path in arg for path in mount_paths[:2]) for arg in plan.argv)
    assert not any(str(item.host_path) in arg for item in secrets[:2] for arg in plan.argv)
    assert any(mount_paths[2] in arg for arg in plan.argv)
    assert "SM_WORKSPACE_GIT_SSH_BROKER=1" in plan.argv
    assert "SM_EGRESS_RAW_CONNECT_TARGETS=" in plan.egress_proxy_argv


def test_docker_plan_maps_git_mirror_from_trusted_daemon_root(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        RuntimePolicyError,
        WorkspaceVolumeMount,
    )

    mirror_root = tmp_path / "agent-data" / "git-mirror"
    mirror = mirror_root / "repository"
    (mirror / "objects").mkdir(parents=True)
    policy = AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
        git_mirror_root=str(mirror_root),
        daemon_git_mirror_root="/var/lib/tenon/workspace-runtime/git-mirror",
    )
    compiler = DockerRuntimePlanCompiler(policy)
    command = parse_runtime_start_command(start_payload())
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="/dev/sda",
        writer_epoch=7,
    )

    plan = compiler.compile(command, mount, git_mirror_path=str(mirror))

    assert "SM_WORKSPACE_GIT_MIRROR_PATH=/run/tenon-git-mirror" in plan.argv
    assert (
        "type=bind,src=/var/lib/tenon/workspace-runtime/git-mirror/repository,"
        "dst=/run/tenon-git-mirror,readonly"
    ) in plan.argv
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(RuntimePolicyError, match="outside the trusted root"):
        compiler.compile(command, mount, git_mirror_path=str(outside))


def test_docker_plan_compiles_isolated_inference_broker_and_second_egress_proxy(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.broker_ipc import BrokerIpcMount
    from workspace_runtime_agent.ipc import RuntimeIpcMount
    from workspace_runtime_agent.runtime import AgentRuntimePolicy, DockerRuntimePlanCompiler, WorkspaceVolumeMount

    spec = runtime_spec_payload()
    spec["plugin_environment"].update({
        "SM_WORKSPACE_PUBLIC_WEB_EGRESS": "1",
            "SM_WORKSPACE_INFERENCE_ENDPOINT": "http://sm-inference-broker:8181/v1/workspaces/123e4567-e89b-12d3-a456-426614174001",
        "SM_WORKSPACE_INFERENCE_MODELS_JSON": "[{\"apiType\":\"chat-completions\",\"id\":\"company/gpt\",\"maxInputTokens\":32768,\"maxOutputTokens\":8192,\"name\":\"company/gpt\",\"url\":\"http://sm-inference-broker:8181/v1/workspaces/123e4567-e89b-12d3-a456-426614174001/chat/completions\"}]",
        "SM_WORKSPACE_INFERENCE_EGRESS_HOSTS": "api.example.test",
    })
    command = parse_runtime_start_command(start_payload(spec=spec))
    # macOS 的 AF_UNIX 路径上限远小于 pytest 临时目录；这里刻意使用短根目录，
    # 同时覆盖 Agent 实际采用的短 broker socket subpath。
    ipc_root = Path("/tmp") / f"smib-{uuid.uuid4().hex[:8]}"
    runtime_dir = ipc_root / WORKSPACE_ID / "7"
    runtime_dir.mkdir(parents=True)
    runtime_socket = runtime_dir / "control.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(runtime_socket))
    try:
        compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=((IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),),
            network_name="sm-workspace-runtime", ipc_root=str(ipc_root),
            ipc_volume_name="tenon_workspace_runtime_ipc", require_ipc=True,
        ))
        plan = compiler.compile(
            command,
            WorkspaceVolumeMount(WORKSPACE_ID, f"resource-volume://{WORKSPACE_ID}", f"/srv/workspaces/{WORKSPACE_ID}", "/dev/sda", 7),
            ipc_mount=RuntimeIpcMount(host_directory=runtime_dir, host_socket=runtime_socket),
            broker_ipc_mount=BrokerIpcMount(host_directory=ipc_root / "b-0123456789abcdef0123456789abcdef", host_socket=ipc_root / "b-0123456789abcdef0123456789abcdef" / "admit.sock"),
        )
    finally:
        listener.close()
        shutil.rmtree(ipc_root, ignore_errors=True)

    assert plan.broker_name == f"sm-inference-broker-{WORKSPACE_ID}-7"
    assert "--network-alias" in plan.broker_argv
    assert "sm-inference-broker" in plan.broker_argv
    assert "SM_BROKER_AGENT_SOCKET=/run/tenon/broker/admit.sock" in plan.broker_argv
    assert "--no-healthcheck" in plan.broker_argv
    assert "SM_EGRESS_ALLOWED_HOSTS=api.example.test" in plan.broker_egress_proxy_argv
    assert "SM_EGRESS_MODE=egress_only" in plan.broker_egress_proxy_argv
    assert "SM_EGRESS_PUBLIC_WEB=1" in plan.egress_proxy_argv
    assert not any("SM_EGRESS_PUBLIC_WEB" in item for item in plan.broker_egress_proxy_argv)
    assert "SM_EGRESS_ALLOWED_PORTS=443,2222" in plan.egress_proxy_argv
    assert "--no-healthcheck" in plan.broker_egress_proxy_argv
    assert "sm.workspace.inference_egress_proxy=true" in plan.broker_egress_proxy_argv
    assert "api.example.test" not in plan.egress_proxy_argv


def test_docker_plan_aligns_memory_high_for_supported_linux_page_sizes():
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    requested_memory_high = 900 * 1024**2 + 12_345
    spec = runtime_spec_payload()
    spec["resources"]["memory_high_bytes"] = requested_memory_high
    command = parse_runtime_start_command(start_payload(spec=spec))
    compiler = DockerRuntimePlanCompiler(
        AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=(
                (IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),
            ),
            network_name="sm-workspace-runtime",
        )
    )

    plan = compiler.compile(
        command,
        WorkspaceVolumeMount(
            workspace_id=WORKSPACE_ID,
            volume_ref=f"resource-volume://{WORKSPACE_ID}",
            host_path=f"/srv/workspaces/{WORKSPACE_ID}",
            io_device_path="/dev/sda",
            writer_epoch=7,
        ),
    )

    expected = requested_memory_high - (requested_memory_high % (64 * 1024))
    assert plan.memory_high_bytes == expected
    assert plan.memory_high_bytes % (4 * 1024) == 0
    assert plan.memory_high_bytes % (16 * 1024) == 0
    assert plan.memory_high_bytes % (64 * 1024) == 0
    assert plan.argv[plan.argv.index("--memory-reservation") + 1] == str(expected)


@pytest.mark.parametrize(
    ("ipc_volume_name", "message"),
    (
        ("", "required"),
        ("../runtime-ipc", "invalid"),
        ("runtime ipc", "invalid"),
    ),
)
def test_runtime_policy_requires_a_safe_ipc_volume_when_ipc_is_enabled(
    ipc_volume_name,
    message,
):
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        RuntimePolicyError,
    )

    with pytest.raises(RuntimePolicyError, match=message):
        AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=(
                (
                    IMAGE_DIGEST,
                    f"registry.internal/code-server@{IMAGE_DIGEST}",
                ),
            ),
            network_name="sm-workspace-runtime",
            ipc_volume_name=ipc_volume_name,
            require_ipc=True,
        )


def test_docker_plan_accepts_explicit_allowlisted_ssh_port():
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    spec = runtime_spec_payload()
    spec["network"]["allowed_ports"] = [2223]
    spec["plugin_environment"]["SM_WORKSPACE_GIT_REMOTE_URL"] = (
        "ssh://git@git.panel.example.com:2223/team/repository.git"
    )
    command = parse_runtime_start_command(start_payload(spec=spec))
    compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((
            IMAGE_DIGEST,
            f"registry.internal/code-server@{IMAGE_DIGEST}",
        ),),
        network_name="sm-workspace-runtime",
    ))
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="/dev/sda",
        writer_epoch=7,
    )

    plan = compiler.compile(command, mount)

    assert "SM_EGRESS_ALLOWED_PORTS=2223" in plan.egress_proxy_argv
    assert "SM_EGRESS_RAW_CONNECT_TARGETS=git.panel.example.com:2223" in (
        plan.egress_proxy_argv
    )
    assert any(
        item.startswith(
            "SM_WORKSPACE_GIT_REMOTE_URL="
            "ssh://git@git.panel.example.com:2223/"
        )
        for item in plan.argv
    )


def test_local_runtime_only_maps_configured_git_host_to_docker_host_gateway():
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    spec = runtime_spec_payload()
    spec["network"] = {
        **spec["network"],
        "allowed_ports": [443],
    }
    spec["plugin_environment"]["SM_WORKSPACE_GIT_REMOTE_URL"] = (
        "ssh://git@git.panel.example.com:443/team/repository.git"
    )
    command = parse_runtime_start_command(start_payload(spec=spec))
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="",
        writer_epoch=7,
    )
    compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((
            IMAGE_DIGEST,
            f"registry.internal/code-server@{IMAGE_DIGEST}",
        ),),
        network_name="sm-workspace-runtime",
        local_git_host_gateway_host="git.panel.example.com",
    ))

    plan = compiler.compile(command, mount)

    assert plan.local_git_host_gateway_host == "git.panel.example.com"
    assert "--add-host" in plan.egress_proxy_argv
    assert "git.panel.example.com:host-gateway" in plan.egress_proxy_argv
    assert "host.docker.internal:host-gateway" in plan.egress_proxy_argv

    production_plan = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((
            IMAGE_DIGEST,
            f"registry.internal/code-server@{IMAGE_DIGEST}",
        ),),
        network_name="sm-workspace-runtime",
    )).compile(command, mount)
    assert "--add-host" not in production_plan.egress_proxy_argv
    assert production_plan.local_git_host_gateway_host is None


def test_local_runtime_maps_storage_host_gateway_only_when_allowlisted():
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    spec = runtime_spec_payload()
    spec["network"] = {
        **spec["network"],
        "allowed_hosts": ["localhost", "storage.localhost"],
        "allowed_ports": [80],
    }
    spec["plugin_environment"]["SM_WORKSPACE_GIT_REMOTE_URL"] = (
        "http://localhost:80/team/repository.git"
    )
    command = parse_runtime_start_command(start_payload(spec=spec))
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="",
        writer_epoch=7,
    )
    plan = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
        local_storage_host_gateway_host="storage.localhost",
    )).compile(command, mount)

    assert plan.local_storage_host_gateway_host == "storage.localhost"
    assert "storage.localhost:host-gateway" in plan.egress_proxy_argv
    assert "host.docker.internal:host-gateway" in plan.egress_proxy_argv
    assert (
        "SM_EGRESS_HOST_GATEWAY_MAP=storage.localhost=host.docker.internal"
        in plan.egress_proxy_argv
    )


def test_runtime_spec_accepts_allowlisted_workspace_git_bootstrap_environment():
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload()
    spec["network"] = {
        **spec["network"],
        "allowed_hosts": ["panel.example.com", "git.panel.example.com"],
    }
    spec["environment"]["SM_PANEL_PUBLIC_URL"] = "https://panel.example.com/"
    spec["plugin_environment"] = {
        "SM_WORKSPACE_GIT_REMOTE_URL": (
            "ssh://git@git.panel.example.com:2222/sm-p-project/repository.git"
        ),
        "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
    }

    parsed = parse_runtime_spec(spec)

    assert dict(parsed.environment)["SM_WORKSPACE_GIT_DEFAULT_BRANCH"] == "main"


def test_runtime_spec_accepts_extension_manifest_above_legacy_environment_limit():
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload()
    manifest = json.dumps(
        [{"extension_id": "vendor.safe", "padding": "x" * 3_000}],
        separators=(",", ":"),
    )
    assert len(manifest.encode("utf-8")) > 2_048
    spec["plugin_environment"]["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"] = manifest

    parsed = parse_runtime_spec(spec)

    assert dict(parsed.plugin_environment)["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"] == manifest


def _extension_manifest_with_exact_utf8_size(size: int) -> str:
    """Return a syntactically valid manifest with an exact UTF-8 byte size."""
    prefix = '[{"extension_id":"vendor.safe","padding":"'
    suffix = '"}]'
    remaining = size - len((prefix + suffix).encode("utf-8"))
    assert remaining >= 0
    value = prefix + ("界" * (remaining // 3)) + ("x" * (remaining % 3)) + suffix
    assert len(value.encode("utf-8")) == size
    return value


def _workspace_environment_with_exact_total_size(total_size: int) -> dict[str, str]:
    """Build a valid Workspace environment whose UTF-8 aggregate is exact."""
    environment = dict(runtime_spec_payload()["plugin_environment"])
    environment["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"] = (
        _extension_manifest_with_exact_utf8_size(60_000)
    )
    model_prefix = '[{"model":"'
    model_suffix = '"}]'
    environment["SM_WORKSPACE_INFERENCE_MODELS_JSON"] = (
        model_prefix + ("m" * (2_048 - len(model_prefix) - len(model_suffix))) + model_suffix
    )
    # Keep every hostname valid and unique while reserving a predictable amount
    # of the aggregate budget for the endpoint below.
    environment["SM_WORKSPACE_INFERENCE_EGRESS_HOSTS"] = ",".join(
        ("a" * 50) + f"{index:02d}.example.com" for index in range(25)
    )
    endpoint_prefix = "https://panel.example.com/"
    used = sum(len(value.encode("utf-8")) for value in environment.values())
    endpoint_padding = total_size - used - len(endpoint_prefix.encode("utf-8"))
    assert 0 <= endpoint_padding <= 2_048 - len(endpoint_prefix.encode("utf-8"))
    environment["SM_WORKSPACE_INFERENCE_ENDPOINT"] = endpoint_prefix + ("p" * endpoint_padding)
    assert sum(len(value.encode("utf-8")) for value in environment.values()) == total_size
    return environment


@pytest.mark.parametrize("size", [59_999, 60_000])
def test_runtime_spec_accepts_extension_manifest_at_utf8_value_budget(size: int):
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload()
    manifest = _extension_manifest_with_exact_utf8_size(size)
    spec["plugin_environment"]["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"] = manifest

    parsed = parse_runtime_spec(spec)

    assert dict(parsed.plugin_environment)["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"] == manifest


def test_runtime_spec_rejects_extension_manifest_over_utf8_value_budget():
    from src.apps.core.runtime_control.contracts import ContractValidationError
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload()
    spec["plugin_environment"]["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"] = (
        _extension_manifest_with_exact_utf8_size(60_001)
    )

    with pytest.raises(ContractValidationError, match="environment value is invalid"):
        parse_runtime_spec(spec)


@pytest.mark.parametrize("total_size", [65_535, 65_536])
def test_runtime_spec_accepts_workspace_environment_at_aggregate_budget(total_size: int):
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload(
        plugin_environment=_workspace_environment_with_exact_total_size(total_size)
    )

    parsed = parse_runtime_spec(spec)

    assert sum(
        len(value.encode("utf-8")) for value in dict(parsed.plugin_environment).values()
    ) == total_size


def test_runtime_spec_rejects_workspace_environment_over_aggregate_budget():
    from src.apps.core.runtime_control.contracts import ContractValidationError
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload(
        plugin_environment=_workspace_environment_with_exact_total_size(65_537)
    )

    with pytest.raises(ContractValidationError, match="Workspace Runtime environment is too large"):
        parse_runtime_spec(spec)


def test_runtime_spec_accepts_localhost_domain_only_for_loopback_runtime_testing():
    from workspace_runtime_contracts import parse_runtime_spec

    spec = runtime_spec_payload()
    spec["network"] = {
        **spec["network"],
        "allowed_hosts": ["localhost"],
        "allowed_ports": [18080, 18081],
    }
    spec["environment"]["SM_PANEL_PUBLIC_URL"] = "http://localhost:18081"
    spec["plugin_environment"] = {
        "SM_WORKSPACE_GIT_REMOTE_URL": "http://localhost:18080/project/repository.git",
        "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
    }

    parsed = parse_runtime_spec(spec)

    assert parsed.network.allowed_hosts == ("localhost",)


def test_runtime_spec_accepts_reserved_localhost_subdomain_for_browser_runtime_testing():
    from workspace_runtime_contracts import parse_runtime_spec

    host = "workspace-0123456789ab.localhost"
    spec = runtime_spec_payload()
    spec["network"] = {
        **spec["network"],
        "allowed_hosts": [host],
        "allowed_ports": [18081],
    }
    spec["environment"]["SM_PANEL_PUBLIC_URL"] = f"http://{host}:18081"
    spec["plugin_environment"] = {
        "SM_WORKSPACE_GIT_REMOTE_URL": f"http://{host}:18081/project/repository.git",
        "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
    }

    parsed = parse_runtime_spec(spec)

    assert parsed.network.allowed_hosts == (host,)

    spec["network"]["allowed_hosts"] = [f"{host}.evil.test"]
    spec["environment"]["SM_PANEL_PUBLIC_URL"] = f"http://{host}.evil.test:18081"
    spec["plugin_environment"]["SM_WORKSPACE_GIT_REMOTE_URL"] = (
        f"http://{host}.evil.test:18081/project/repository.git"
    )
    with pytest.raises(ValueError, match="Panel URL"):
        parse_runtime_spec(spec)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SM_WORKSPACE_GIT_REMOTE_URL", "https://evil.example/repository.git"),
        ("SM_WORKSPACE_GIT_REMOTE_URL", "file:///tmp/repository"),
        ("SM_WORKSPACE_GIT_DEFAULT_BRANCH", "../main"),
        ("SM_WORKSPACE_PROJECT_ID", "not-a-workspace-project"),
        ("SM_PANEL_PUBLIC_URL", "https://panel.example.com/untrusted/path"),
    ],
)
def test_runtime_spec_rejects_unsafe_workspace_git_bootstrap_environment(name, value):
    from workspace_runtime_contracts import (
        ContractValidationError,
        parse_runtime_spec,
    )

    spec = runtime_spec_payload()
    spec["environment"] = {**spec["environment"], name: value}

    with pytest.raises(ContractValidationError):
        parse_runtime_spec(spec)


def test_docker_plan_mounts_managed_docker_volume_at_workspace_root():
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        WorkspaceVolumeMount,
    )

    command = parse_runtime_start_command(start_payload())
    compiler = DockerRuntimePlanCompiler(AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=((IMAGE_DIGEST, f"registry/code-server@{IMAGE_DIGEST}"),),
        network_name="sm-workspace-runtime",
    ))
    plan = compiler.compile(command, WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="",
        writer_epoch=7,
        docker_volume_name=f"sm-ws-volume-{WORKSPACE_ID}",
    ))

    assert (
        f"type=volume,src=sm-ws-volume-{WORKSPACE_ID},"
        "dst=/workspace,volume-nocopy"
    ) in plan.argv
    assert "--device-read-bps" not in plan.argv
    assert not any(
        item.startswith("type=bind,src=/srv/workspaces/")
        for item in plan.argv
    )


def test_docker_plan_rejects_unmapped_image_and_untrusted_mount(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        RuntimePolicyError,
        WorkspaceVolumeMount,
    )

    command = parse_runtime_start_command(start_payload())
    compiler = DockerRuntimePlanCompiler(
        AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=(),
            network_name="sm-workspace-runtime",
        )
    )
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path="/etc",
        io_device_path="/dev/sda",
        writer_epoch=7,
    )

    with pytest.raises(RuntimePolicyError, match="image"):
        compiler.compile(command, mount)

    mapped = DockerRuntimePlanCompiler(
        AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=(
                (IMAGE_DIGEST, f"registry.internal/code-server@{IMAGE_DIGEST}"),
            ),
            network_name="sm-workspace-runtime",
        )
    )
    with pytest.raises(RuntimePolicyError, match="trusted workspace root"):
        mapped.compile(command, mount)


@pytest.mark.asyncio
async def test_agent_materializes_secret_refs_into_epoch_scoped_read_only_files(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import AgentSecretMaterializer

    secret_ref = "plugin-secret://consumer-plugin/runtime-capability/grant-0001"
    command = parse_runtime_start_command(
        start_payload(
            spec=runtime_spec_payload(
                secret_files=[{
                    "secret_ref": secret_ref,
                    "mount_path": "/run/secrets/workspace-capability",
                    "mode": 0o400,
                }]
            )
        )
    )
    calls = []

    async def resolve(request, refs):
        calls.append((request.lease.lease_id, request.lease.fencing_epoch, refs))
        return {secret_ref: b"capability-token-value"}

    materializer = AgentSecretMaterializer(
        root=tmp_path / "runtime-secrets",
        resolve=resolve,
        apply_owner=lambda fd, uid, gid: None,
    )

    bindings = await materializer.materialize(command)

    assert calls == [(LEASE_ID, 7, (secret_ref,))]
    assert len(bindings) == 1
    binding = bindings[0]
    assert binding.mount_path == "/run/secrets/workspace-capability"
    assert binding.mode == 0o400
    assert binding.host_path.read_bytes() == b"capability-token-value"
    assert binding.host_path.stat().st_mode & 0o777 == 0o400
    assert secret_ref not in str(binding.host_path)
    assert "capability-token-value" not in str(binding)

    await materializer.cleanup(WORKSPACE_ID, 7)
    assert not binding.host_path.exists()


@pytest.mark.asyncio
async def test_agent_secret_startup_reconcile_removes_only_orphan_epochs(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import AgentSecretMaterializer

    secret_ref = "plugin-secret://training-workspace/runtime/capability/grant-0001"
    command = parse_runtime_start_command(
        start_payload(
            spec=runtime_spec_payload(
                secret_files=[{
                    "secret_ref": secret_ref,
                    "mount_path": "/run/secrets/workspace-capability",
                    "mode": 0o400,
                }]
            )
        )
    )

    async def resolve(_request, _refs):
        return {secret_ref: b"capability-token-value"}

    materializer = AgentSecretMaterializer(
        root=tmp_path / "runtime-secrets",
        resolve=resolve,
        apply_owner=lambda fd, uid, gid: None,
    )
    binding = (await materializer.materialize(command))[0]

    assert await materializer.reconcile_orphans({WORKSPACE_ID: 7}) == 0
    assert binding.host_path.is_file()
    assert await materializer.reconcile_orphans({}) == 1
    assert not binding.host_path.exists()


@pytest.mark.asyncio
async def test_agent_secret_materializer_rejects_missing_extra_and_oversized_values(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import AgentSecretMaterializer, RuntimePolicyError

    secret_ref = "plugin-secret://training-workspace/runtime/capability/grant-0001"
    command = parse_runtime_start_command(
        start_payload(
            spec=runtime_spec_payload(
                secret_files=[{
                    "secret_ref": secret_ref,
                    "mount_path": "/run/secrets/workspace-capability",
                    "mode": 0o400,
                }]
            )
        )
    )

    async def missing(_request, _refs):
        return {}

    async def extra(_request, _refs):
        return {secret_ref: b"ok", "plugin-secret://training-workspace/runtime/extra/value": b"bad"}

    async def oversized(_request, _refs):
        return {secret_ref: b"x" * (64 * 1024 + 1)}

    for index, resolver in enumerate((missing, extra, oversized)):
        materializer = AgentSecretMaterializer(
            root=tmp_path / f"secrets-{index}",
            resolve=resolver,
            apply_owner=lambda fd, uid, gid: None,
        )
        with pytest.raises(RuntimePolicyError, match="secret"):
            await materializer.materialize(command)
        assert not (tmp_path / f"secrets-{index}" / WORKSPACE_ID / "7").exists()


@pytest.mark.asyncio
async def test_docker_plan_mounts_only_materialized_secret_file(tmp_path):
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_agent.runtime import (
        AgentRuntimePolicy,
        DockerRuntimePlanCompiler,
        RuntimeSecretMount,
        WorkspaceVolumeMount,
    )

    secret_ref = "plugin-secret://training-workspace/runtime/capability/grant-0001"
    secret_value = "must-never-enter-argv"
    command = parse_runtime_start_command(
        start_payload(
            spec=runtime_spec_payload(
                secret_files=[{
                    "secret_ref": secret_ref,
                    "mount_path": "/run/secrets/workspace-capability",
                    "mode": 0o400,
                }]
            )
        )
    )
    secret_root = tmp_path / "runtime-secrets"
    host_secret = secret_root / WORKSPACE_ID / "7" / "secret-0000"
    host_secret.parent.mkdir(parents=True)
    host_secret.write_text(secret_value)
    host_secret.chmod(0o400)
    compiler = DockerRuntimePlanCompiler(
        AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=((
                IMAGE_DIGEST,
                f"registry.internal/code-server@{IMAGE_DIGEST}",
            ),),
            network_name="sm-workspace-runtime",
            secret_root=str(secret_root),
            daemon_secret_root="/var/lib/docker/volumes/agent-state/_data/control/secrets",
        )
    )
    mount = WorkspaceVolumeMount(
        workspace_id=WORKSPACE_ID,
        volume_ref=f"resource-volume://{WORKSPACE_ID}",
        host_path=f"/srv/workspaces/{WORKSPACE_ID}",
        io_device_path="/dev/sda",
        writer_epoch=7,
    )

    plan = compiler.compile(
        command,
        mount,
        secret_mounts=(RuntimeSecretMount(
            host_path=host_secret,
            mount_path="/run/secrets/workspace-capability",
            mode=0o400,
        ),),
    )

    argv_text = " ".join(plan.argv)
    assert (
        "type=bind,src=/var/lib/docker/volumes/agent-state/_data/control/secrets/"
        f"{WORKSPACE_ID}/7/secret-0000,"
        "dst=/run/secrets/workspace-capability,readonly"
    ) in plan.argv
    assert secret_ref not in argv_text
    assert secret_value not in argv_text
    assert plan.secret_mounts[0].host_path == host_secret


@pytest.mark.asyncio
async def test_lifecycle_materializes_and_cleans_secrets_after_runtime_is_absent(tmp_path):
    events = []
    secrets = FakeSecretController(events)
    lifecycle, _, _, _ = manager(tmp_path, events=events, secrets=secrets)
    spec = runtime_spec_payload(secret_files=[{
        "secret_ref": "plugin-secret://training-workspace/runtime/capability/grant-0001",
        "mount_path": "/run/secrets/workspace-capability",
        "mode": 0o400,
    }])

    await lifecycle.start(start_payload(spec=spec))
    assert events.index("secret.materialize:7") < events.index("runtime.start:7")
    events.clear()

    await lifecycle.stop(stop_payload())

    assert events == [
        "runtime.stop:7",
        "runtime.absent:7",
        "secret.cleanup:7",
        "volume.release:7",
    ]


@pytest.mark.asyncio
async def test_lifecycle_prepares_and_cleans_runtime_ipc_inside_fencing_boundary(tmp_path):
    events = []
    ipcs = FakeIpcController(events)
    lifecycle, _, _, _ = manager(tmp_path, events=events, ipcs=ipcs)

    await lifecycle.start(start_payload())

    assert events.index("ipc.prepare:7") < events.index("runtime.start:7")
    events.clear()
    await lifecycle.stop(stop_payload())
    assert events == [
        "ipc.prepare_stop:user_requested:30",
        "runtime.stop:7",
        "runtime.absent:7",
        "ipc.cleanup:7",
        "volume.release:7",
    ]


@pytest.mark.asyncio
async def test_stop_skips_extension_prepare_after_runtime_process_has_exited(tmp_path):
    from dataclasses import replace

    events = []
    ipcs = FakeIpcController(events)
    lifecycle, runtime, _, _ = manager(tmp_path, events=events, ipcs=ipcs)
    await lifecycle.start(start_payload())
    runtime.observation = replace(
        runtime.observation,
        running=False,
        healthy=False,
        local_port=None,
    )
    events.clear()
    ipcs.fail_prepare_stop = True

    result = await lifecycle.stop(stop_payload())

    assert result.state == "stopped"
    assert result.forced_with_unsaved_risk is False
    assert events == [
        "runtime.stop:7",
        "runtime.absent:7",
        "ipc.cleanup:7",
        "volume.release:7",
    ]


@pytest.mark.asyncio
async def test_idle_stop_waits_for_extension_but_security_stop_forces_cleanup(tmp_path):
    from workspace_runtime_agent.runtime import RuntimeStopSaveBlocked

    events = []
    ipcs = FakeIpcController(events)
    lifecycle, _, _, _ = manager(tmp_path, events=events, ipcs=ipcs)
    await lifecycle.start(start_payload())
    events.clear()
    ipcs.fail_prepare_stop = True

    with pytest.raises(RuntimeStopSaveBlocked):
        await lifecycle.stop(
            stop_payload(
                idempotency_key="agent-stop-idle-0001",
                reason="idle_timeout",
            )
        )
    assert events == ["ipc.prepare_stop:idle_timeout:30"]

    forced_payload = stop_payload(
        idempotency_key="agent-stop-security-0001",
        reason="security_update",
    )
    result = await lifecycle.stop(forced_payload)
    assert result.forced_with_unsaved_risk is True
    repeated = await lifecycle.stop(forced_payload)
    assert repeated.reused is True
    assert repeated.forced_with_unsaved_risk is True
    restarted, _, _, _ = manager(tmp_path, ipcs=FakeIpcController([]))
    replayed_after_restart = await restarted.stop(forced_payload)
    assert replayed_after_restart.reused is True
    assert replayed_after_restart.forced_with_unsaved_risk is True
    assert events[-4:] == [
        "runtime.stop:7",
        "runtime.absent:7",
        "ipc.cleanup:7",
        "volume.release:7",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    (
        {"saved": False, "dirty": {"dirty_documents": []}},
        {"saved": True, "dirty": {"dirty_documents": ["a.py"]}},
        {"saved": True, "dirty": {"dirty_documents": [], "collection_failed": True}},
        {"saved": True, "dirty": {"dirty_documents": [], "dirty_documents_truncated": True}},
    ),
)
async def test_stop_save_blocked_preserves_running_record_and_writer(tmp_path, result):
    from workspace_runtime_agent.runtime import RuntimeStopSaveBlocked

    events = []
    ipcs = FakeIpcController(events)
    from workspace_runtime_agent.state import AgentStateStore
    lifecycle, runtime, _, _ = manager(tmp_path, events=events, ipcs=ipcs)
    state = AgentStateStore(tmp_path / "agent.sqlite3")
    await lifecycle.start(start_payload())
    events.clear()
    ordinary_prepare = ipcs.prepare_stop

    async def prepare_stop(**kwargs):
        await ordinary_prepare(**kwargs)
        return result

    ipcs.prepare_stop = prepare_stop
    with pytest.raises(RuntimeStopSaveBlocked) as caught:
        await lifecycle.stop(stop_payload())
    assert caught.value.runtime_id == runtime.observation.runtime_id
    assert runtime.observation.running is True
    assert state.get(WORKSPACE_ID).state == "running"
    assert events == ["ipc.prepare_stop:user_requested:30"]
    ipcs.prepare_stop = ordinary_prepare
    stopped = await lifecycle.stop(stop_payload())
    assert stopped.state == "stopped"
    assert stopped.forced_with_unsaved_risk is False


@pytest.mark.asyncio
async def test_user_confirmed_stop_retains_auditable_unsaved_risk(tmp_path):
    from workspace_runtime_agent.runtime import RuntimeStopSaveBlocked
    events = []
    ipcs = FakeIpcController(events)
    lifecycle, runtime, _, _ = manager(tmp_path, events=events, ipcs=ipcs)
    await lifecycle.start(start_payload())
    ipcs.fail_prepare_stop = True
    with pytest.raises(RuntimeStopSaveBlocked):
        await lifecycle.stop(stop_payload(reason="user_requested", idempotency_key="ordinary-stop-protected"))
    assert runtime.observation.running is True
    result = await lifecycle.stop(stop_payload(reason="user_confirmed", idempotency_key="explicit-stop-warning-accepted"))
    assert result.state == "stopped"
    assert result.forced_with_unsaved_risk is True
    assert "ipc.prepare_stop:user_confirmed:30" in events


@pytest.mark.asyncio
async def test_user_requested_stop_preserves_runtime_when_editor_extension_is_unavailable(tmp_path):
    from workspace_runtime_agent.runtime import RuntimeStopSaveBlocked
    from workspace_runtime_agent.state import AgentStateStore

    events = []
    ipcs = FakeIpcController(events)
    lifecycle, runtime, _, _ = manager(tmp_path, events=events, ipcs=ipcs)
    await lifecycle.start(start_payload())
    events.clear()
    ipcs.fail_prepare_stop = True

    with pytest.raises(RuntimeStopSaveBlocked):
        await lifecycle.stop(
            stop_payload(idempotency_key="agent-stop-user-confirmed-0001")
        )
    assert runtime.observation.running
    assert AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID).state == "running"
    assert events == ["ipc.prepare_stop:user_requested:30"]
    ipcs.fail_prepare_stop = False
    result = await lifecycle.stop(stop_payload(idempotency_key="agent-stop-user-confirmed-0001"))
    assert result.state == "stopped"
    assert not result.forced_with_unsaved_risk


@pytest.mark.asyncio
async def test_start_failure_cleans_materialized_secrets_before_writer_release(tmp_path):
    events = []
    secrets = FakeSecretController(events)
    lifecycle, runtime, _, _ = manager(tmp_path, events=events, secrets=secrets)
    runtime.fail_start = True
    spec = runtime_spec_payload(secret_files=[{
        "secret_ref": "plugin-secret://training-workspace/runtime/capability/grant-0001",
        "mount_path": "/run/secrets/workspace-capability",
        "mode": 0o400,
    }])

    with pytest.raises(RuntimeError, match="start failed"):
        await lifecycle.start(start_payload(spec=spec))

    assert events[-4:] == [
        "runtime.stop:7",
        "runtime.absent:7",
        "secret.cleanup:7",
        "volume.release:7",
    ]


def test_agent_state_startup_reconcile_marks_nonterminal_runtime_absent(tmp_path):
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from workspace_runtime_agent.state import AgentStateStore

    state = AgentStateStore(tmp_path / "agent.sqlite3")
    command = parse_runtime_start_command(start_payload())
    state.begin_start(command, now=1000)
    state.mark_starting(command, writer_epoch=7, now=1001)

    changed = state.mark_all_absent(now=1002)
    record = state.get(WORKSPACE_ID)

    assert changed == (WORKSPACE_ID,)
    assert record.state == "failed"
    assert record.container_id is None
    assert record.writer_epoch is None
    assert state.mark_all_absent(now=1003) == ()


def test_runtime_cache_observation_rejects_invalid_kind_or_result() -> None:
    """R48：RuntimeCacheObservation 对非法 cache_kind / result 必须直接抛 RuntimePolicyError。

    覆盖 dataclass guard 自身，与 gateway 侧 _validate_agent_cache_item 的 wire 校验对称。
    """
    from workspace_runtime_agent.runtime import (
        RuntimeCacheObservation,
        RuntimePolicyError,
    )

    with pytest.raises(RuntimePolicyError, match="runtime cache observation is invalid"):
        RuntimeCacheObservation(cache_kind="bogus", result="hit")
    with pytest.raises(RuntimePolicyError, match="runtime cache observation is invalid"):
        RuntimeCacheObservation(cache_kind="image", result="bogus")


def test_runtime_cache_observation_rejects_hit_with_bytes() -> None:
    """R48：命中缓存不应携带下载进度字节，hit+bytes 必须抛错。"""
    from workspace_runtime_agent.runtime import (
        RuntimeCacheObservation,
        RuntimePolicyError,
    )

    with pytest.raises(RuntimePolicyError, match="runtime cache observation bytes are invalid"):
        RuntimeCacheObservation(
            cache_kind="image", result="hit", downloaded_bytes=1
        )
    with pytest.raises(RuntimePolicyError, match="runtime cache observation bytes are invalid"):
        RuntimeCacheObservation(
            cache_kind="image", result="hit", total_bytes=1
        )


def test_runtime_cache_observation_rejects_bool_or_negative_bytes() -> None:
    """R48：bool、负数、非 int 的字节字段必须被拒绝，避免错误进度展示。"""
    from workspace_runtime_agent.runtime import (
        RuntimeCacheObservation,
        RuntimePolicyError,
    )

    # bool 虽是 int 子类，但语义不是字节数，必须拒绝
    with pytest.raises(RuntimePolicyError, match="runtime cache observation bytes are invalid"):
        RuntimeCacheObservation(
            cache_kind="image", result="miss", downloaded_bytes=True
        )
    with pytest.raises(RuntimePolicyError, match="runtime cache observation bytes are invalid"):
        RuntimeCacheObservation(
            cache_kind="image", result="miss", total_bytes=False
        )
    # 负数字节无意义
    with pytest.raises(RuntimePolicyError, match="runtime cache observation bytes are invalid"):
        RuntimeCacheObservation(
            cache_kind="volume", result="miss", downloaded_bytes=-1
        )
    with pytest.raises(RuntimePolicyError, match="runtime cache observation bytes are invalid"):
        RuntimeCacheObservation(
            cache_kind="volume", result="miss", total_bytes=-100
        )


def test_runtime_cache_observation_accepts_miss_with_optional_bytes() -> None:
    """R48：miss / unknown 允许携带可选 downloaded_bytes / total_bytes，且 to_dict 仅输出非 None 字段。"""
    from workspace_runtime_agent.runtime import RuntimeCacheObservation

    only_downloaded = RuntimeCacheObservation(
        cache_kind="image", result="miss", downloaded_bytes=1024
    )
    assert only_downloaded.total_bytes is None
    assert only_downloaded.to_dict() == {
        "cache_kind": "image",
        "result": "miss",
        "downloaded_bytes": 1024,
    }

    both = RuntimeCacheObservation(
        cache_kind="volume",
        result="miss",
        downloaded_bytes=2048,
        total_bytes=4096,
    )
    assert both.to_dict() == {
        "cache_kind": "volume",
        "result": "miss",
        "downloaded_bytes": 2048,
        "total_bytes": 4096,
    }

    # unknown 同样允许携带字节
    unknown = RuntimeCacheObservation(
        cache_kind="image", result="unknown", total_bytes=8192
    )
    assert unknown.downloaded_bytes is None
    assert unknown.to_dict() == {
        "cache_kind": "image",
        "result": "unknown",
        "total_bytes": 8192,
    }

    # 不携带字节的 miss 仍合法
    bare = RuntimeCacheObservation(cache_kind="image", result="miss")
    assert bare.to_dict() == {"cache_kind": "image", "result": "miss"}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_ipcs, grace_seconds", [(True, 30), (False, 0)])
async def test_normal_stop_cannot_skip_save_protection(tmp_path, missing_ipcs, grace_seconds):
    from workspace_runtime_agent.runtime import RuntimeStopSaveBlocked
    from workspace_runtime_agent.state import AgentStateStore

    events = []
    lifecycle, runtime, _, _ = manager(tmp_path, events=events, missing_ipcs=missing_ipcs)
    await lifecycle.start(start_payload())
    events.clear()
    with pytest.raises(RuntimeStopSaveBlocked):
        await lifecycle.stop({**stop_payload(), "grace_seconds": grace_seconds})
    assert runtime.observation.running
    assert AgentStateStore(tmp_path / "agent.sqlite3").get(WORKSPACE_ID).state == "running"
    assert not events
    result = await lifecycle.stop({
        **stop_payload(reason="admin_forced", idempotency_key="force-approved-test"),
        "grace_seconds": grace_seconds,
    })
    assert result.state == "stopped"
    assert result.forced_with_unsaved_risk


@pytest.mark.asyncio
async def test_replay_after_stop_and_replacement(tmp_path):
    from workspace_runtime_agent.state import AgentStateConflict, StaleAgentCommand

    client, _, volumes, events = manager(tmp_path)
    start, stop = start_payload(), stop_payload()
    await client.start(start)
    await client.stop(stop)
    before = list(events)
    with pytest.raises(AgentStateConflict):
        await client.start(start)
    assert events == before
    assert client._lifecycle._state.get(WORKSPACE_ID).state == "stopped"
    await client.start(start_payload(
        epoch=8, lease_id=str(uuid.uuid4()), placement_version=4,
        idempotency_key="agent-start-replacement-0008",
    ))
    before = list(events)
    for operation, payload in ((client.stop, stop), (client.start, start)):
        with pytest.raises(StaleAgentCommand):
            await operation(payload)
    assert events == before
    assert volumes.writer_epoch == 8


@pytest.mark.asyncio
async def test_queued_start_rechecks_expiry(tmp_path):
    from workspace_runtime_agent.state import AgentStateConflict

    client, _, _, events = manager(tmp_path)
    payload = start_payload()
    async with client._lifecycle._operation_lock(WORKSPACE_ID):
        task = asyncio.create_task(client.start(payload))
        await asyncio.sleep(0)
        client._lifecycle._clock = lambda: payload["lease"]["expires_at"]
    with pytest.raises(AgentStateConflict, match="expired"):
        await task
    assert not events
    assert client._lifecycle._state.get(WORKSPACE_ID) is None


@pytest.mark.asyncio
async def test_cancel_during_mount_releases_writer_after_attach(tmp_path):
    client, _, volumes, events = manager(tmp_path)
    attached, resume = asyncio.Event(), asyncio.Event()
    mount = volumes.fence_and_mount

    async def delayed_mount(*args):
        result = await mount(*args)
        attached.set()
        await resume.wait()
        return result

    volumes.fence_and_mount = delayed_mount
    task = asyncio.create_task(client.start(start_payload()))
    await asyncio.wait_for(attached.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert volumes.writer_epoch is None
    assert "runtime.start:7" not in events


@pytest.mark.asyncio
@pytest.mark.parametrize("starting", [True, False])
async def test_cleanup_continues_after_secret_failure(tmp_path, starting):
    events = []
    secrets = FakeSecretController(events)
    client, runtime, volumes, _ = manager(
        tmp_path, events=events, secrets=secrets, ipcs=FakeIpcController(events)
    )

    async def fail_cleanup(*args):
        raise RuntimeError("secret cleanup failed")

    cleanup = secrets.cleanup
    secrets.cleanup = fail_cleanup
    stop = stop_payload()
    if starting:
        runtime.fail_start = True
        with pytest.raises(RuntimeError, match="start failed"):
            await client.start(start_payload())
    else:
        await client.start(start_payload())
        with pytest.raises(RuntimeError, match="secret cleanup failed"):
            await client.stop(stop)
    assert "ipc.cleanup:7" in events
    assert volumes.writer_epoch is None
    record = client._lifecycle._state.get(WORKSPACE_ID)
    assert record.writer_epoch is None
    assert record.container_id is None
    assert record.state == ("failed" if starting else "stopping")
    if not starting:
        secrets.cleanup = cleanup
        assert (await client.stop(stop)).state == "stopped"


@pytest.mark.asyncio
async def test_independent_workspaces_do_not_share_operation_locks(tmp_path):
    client, _, _, _ = manager(tmp_path)
    lifecycle = client._lifecycle
    other = str(uuid.UUID(int=uuid.UUID(WORKSPACE_ID).int ^ 64))
    async with lifecycle._operation_lock(WORKSPACE_ID):
        assert lifecycle._operation_lock(WORKSPACE_ID).locked()
        assert not lifecycle._operation_lock(other).locked()
    assert not lifecycle._operation_locks


@pytest.mark.asyncio
async def test_expiry_during_health_check_rolls_back(tmp_path):
    from workspace_runtime_agent.state import AgentStateConflict

    client, runtime, volumes, events = manager(tmp_path)
    payload = start_payload()

    async def delayed_health(observation):
        client._lifecycle._clock = lambda: payload["lease"]["expires_at"]

    runtime.wait_healthy = delayed_health
    with pytest.raises(AgentStateConflict, match="expired"):
        await client.start(payload)
    assert volumes.writer_epoch is None
    assert events[-3:] == ["runtime.stop:7", "runtime.absent:7", "volume.release:7"]


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [7, 8])
async def test_partial_mount_failure_respects_writer_epoch(tmp_path, writer):
    client, _, volumes, _ = manager(tmp_path)

    async def partial_mount(*args):
        volumes.writer_epoch = writer
        raise RuntimeError("mount interrupted")

    volumes.fence_and_mount = partial_mount
    with pytest.raises(RuntimeError, match="mount interrupted"):
        await client.start(start_payload())
    assert volumes.writer_epoch == (None if writer == 7 else 8)


@pytest.mark.asyncio
async def test_cancel_during_secret_write_cannot_recreate_cleaned_files(tmp_path):
    import threading
    from workspace_runtime_agent.runtime import AgentSecretMaterializer

    ref = "plugin-secret://consumer-plugin/runtime-capability/grant-0001"
    spec = runtime_spec_payload(secret_files=[{
        "secret_ref": ref,
        "mount_path": "/run/secrets/workspace-capability",
        "mode": 0o400,
    }])

    async def resolve(request, refs):
        return {ref: b"test-value"}

    root = tmp_path / "runtime-secrets"
    secrets = AgentSecretMaterializer(
        root=root, resolve=resolve, apply_owner=lambda fd, uid, gid: None,
    )
    started, resume, finished = threading.Event(), threading.Event(), threading.Event()
    write = secrets._write

    def delayed_write(*args):
        started.set()
        try:
            assert resume.wait(3)
            return write(*args)
        finally:
            finished.set()

    secrets._write = delayed_write
    client, _, volumes, _ = manager(tmp_path, secrets=secrets)
    task = asyncio.create_task(client.start(start_payload(spec=spec)))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.wait({task}, timeout=0.1)
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(finished.wait, 2)
    assert not list(root.rglob("secret-*"))
    assert volumes.writer_epoch is None


def test_agent_lifecycle_security_matrix():
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        row for row in security_matrix()
        if row["id"] == "training_workspace.agent_lifecycle"
    )
    assert entry["required_permissions"] == ["runtime.connect"]
    coverage = " ".join(entry["must_cover"])
    for boundary in ("旧租约", "卷", "密钥写入", "子进程", "重复派发"):
        assert boundary in coverage


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["replaced", "interrupted", "unhealthy", "scan_cancelled"])
async def test_replay_verifies_live_container_before_reuse(tmp_path, fault):
    from dataclasses import replace
    from workspace_runtime_agent.runtime import RuntimePolicyError

    client, runtime, volumes, events = manager(tmp_path)
    payload = start_payload()
    await client.start(payload)
    if fault == "replaced":
        runtime.observation = replace(runtime.observation, container_id="replacement")
    elif fault == "unhealthy":
        runtime.observation = replace(runtime.observation, healthy=False)
    elif fault == "scan_cancelled":
        async def cancelled_usage(workspace_id):
            raise asyncio.CancelledError

        volumes.usage = cancelled_usage
    else:
        async def interrupted(workspace_id):
            raise asyncio.CancelledError

        runtime.inspect_workspace = interrupted
    error = asyncio.CancelledError if fault in {"interrupted", "scan_cancelled"} else RuntimePolicyError
    with pytest.raises(error):
        await client.start(payload)
    assert "runtime.stop:7" not in events
    assert events.count("runtime.start:7") == 1
    assert volumes.writer_epoch == 7


def test_public_web_flag_rejects_preview_recovery_and_invalid_values():
    from src.apps.core.runtime_control.contracts import ContractValidationError
    from workspace_runtime_contracts import parse_runtime_start_command

    spec = runtime_spec_payload()
    spec["plugin_environment"]["SM_WORKSPACE_PUBLIC_WEB_EGRESS"] = "anything"
    with pytest.raises(ContractValidationError):
        parse_runtime_start_command(start_payload(spec=spec))
    for marker in ("SM_WORKSPACE_ENV_PREVIEW", "SM_WORKSPACE_RECOVERY_LIMIT_BYTES"):
        spec = runtime_spec_payload()
        spec["network"].update(dns_policy="deny_all", allowed_hosts=[], allowed_ports=[])
        spec["plugin_environment"] = {marker: "1", "SM_WORKSPACE_PUBLIC_WEB_EGRESS": "1"}
        with pytest.raises(ContractValidationError):
            parse_runtime_start_command(start_payload(spec=spec))
