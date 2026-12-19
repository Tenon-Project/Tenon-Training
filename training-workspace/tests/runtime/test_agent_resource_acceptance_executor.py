from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import importlib.util
import itertools
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


PLUGIN_ROOT = plugin_paths_for(__file__).root
WORKSPACE_A = "123e4567-e89b-12d3-a456-426614174080"
WORKSPACE_B = "123e4567-e89b-12d3-a456-426614174081"


def _load_module():
    module_name = "workspace_runtime_resource_acceptance_executor"
    module_path = (
        PLUGIN_ROOT / "deploy/workspace-runtime-agent/resource_acceptance_executor.py"
    )
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load Runtime resource acceptance executor")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _plan() -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": "ready_for_execution",
        "maintenance_window_id": "123e4567-e89b-12d3-a456-426614174082",
        "budget": {
            "duration_seconds": 10,
            "sample_interval_ms": 250,
            "host_latency_budget_ms": 500,
            "peer_latency_budget_ms": 500,
            "io_throughput_tolerance_percent": 25,
            "io_iops_tolerance_percent": 25,
            "maximum_written_bytes": 128 * 1024**2,
            "maximum_memory_probe_bytes": 3 * 1024**3,
            "egress_throughput_tolerance_percent": 25,
            "maximum_egress_bytes": 64 * 1024**2,
            "allowed_egress_probe_url": "https://egress-allow.example.test/upload",
            "denied_egress_probes": [
                {
                    "category": "private_control_plane",
                    "url": "https://metadata.internal.example.test/",
                },
                {
                    "category": "lateral_scan",
                    "url": "https://lateral.internal.example.test/",
                },
                {
                    "category": "mining_pool",
                    "url": "https://mining-deny.example.test/",
                },
            ],
        },
        "targets": [
            {
                "workspace_id": WORKSPACE_A,
                "workspace_volume_name": (
                    "sm-ws-volume-123e4567-e89b-12d3-a456-426614174090"
                ),
                "runtime_container_id": "a" * 64,
                "runtime_pid": 1234,
                "epoch": 1,
                "spec_sha256": "b" * 64,
                "limits": {
                    "cpu_millicores": 900,
                    "pids": 240,
                    "memory_bytes": 2 * 1024**3,
                    "memory_high_bytes": 1536 * 1024**2,
                    "io": {
                        "BlkioDeviceWriteBps": {
                            "device": "/dev/vdb",
                            "rate": 1_000_000,
                        },
                        "BlkioDeviceWriteIOps": {
                            "device": "/dev/vdb",
                            "rate": 500,
                        },
                    },
                },
                "egress": {
                    "proxy_container_id": "e" * 64,
                    "allowed_hosts": ["egress-allow.example.test"],
                    "allowed_ports": [443],
                    "bps": 1_000_000,
                    "max_connections": 16,
                },
            },
            {
                "workspace_id": WORKSPACE_B,
                "workspace_volume_name": (
                    "sm-ws-volume-123e4567-e89b-12d3-a456-426614174091"
                ),
                "runtime_container_id": "c" * 64,
                "runtime_pid": 1235,
                "epoch": 1,
                "spec_sha256": "d" * 64,
                "limits": {
                    "cpu_millicores": 900,
                    "pids": 240,
                    "memory_bytes": 2 * 1024**3,
                    "memory_high_bytes": 1536 * 1024**2,
                    "io": {
                        "BlkioDeviceWriteBps": {
                            "device": "/dev/vdb",
                            "rate": 1_000_000,
                        },
                        "BlkioDeviceWriteIOps": {
                            "device": "/dev/vdb",
                            "rate": 500,
                        },
                    },
                },
                "egress": {
                    "proxy_container_id": "f" * 64,
                    "allowed_hosts": ["egress-allow.example.test"],
                    "allowed_ports": [443],
                    "bps": 1_000_000,
                    "max_connections": 16,
                },
            },
        ],
        "requirements": [
            {"id": "R40", "status": "pending_execution", "requirement": "cpu"},
            {"id": "R41", "status": "pending_execution", "requirement": "memory"},
        ],
    }


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeRunner:
    def __init__(self, executor, clock: FakeClock, *, peer_latency: float = 0.1):
        self._executor = executor
        self._clock = clock
        self._peer_latency = peer_latency
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, timeout):
        command = tuple(argv)
        self.commands.append(command)
        if command[1:3] == ("exec", "-d"):
            return self._executor.CommandResult(0, "exec-id\n", "")
        if command[1:3] == ("info", "--format"):
            self._clock.advance(0.05)
            return self._executor.CommandResult(0, "27.0.0\n", "")
        if command[1:3] == ("exec", "c" * 64):
            self._clock.advance(self._peer_latency)
            return self._executor.CommandResult(0, "ok", "")
        if command[1:3] == ("inspect", "--format"):
            return self._executor.CommandResult(0, "true\n", "")
        raise AssertionError(f"unexpected command: {command}")


def test_cpu_acceptance_proves_throttling_and_peer_responsiveness():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeRunner(executor, clock)
    reads = iter(
        (
            "0::/system.slice/docker-acceptance.scope\n",
            "usage_usec 1\nnr_periods 1\nnr_throttled 2\nthrottled_usec 3\n",
            "usage_usec 100\nnr_periods 50\nnr_throttled 12\nthrottled_usec 900\n",
        )
    )

    result = executor.run_cpu_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        clock=clock,
        sleeper=clock.advance,
        read_text=lambda _path: next(reads),
    )

    assert result["id"] == "R40"
    assert result["status"] == "passed"
    assert result["evidence"]["nr_throttled_delta"] == 10
    assert result["evidence"]["throttled_usec_delta"] == 897
    assert result["evidence"]["maximum_host_latency_ms"] <= 500
    assert result["evidence"]["maximum_peer_latency_ms"] <= 500
    busy = runner.commands[0]
    assert busy[:5] == (
        "/usr/bin/docker",
        "exec",
        "-d",
        "a" * 64,
        "node",
    )
    assert not any(item in {"sh", "bash", "zsh"} for item in busy)


@pytest.mark.parametrize(
    ("after", "peer_latency", "reason"),
    (
        (
            "usage_usec 100\nnr_periods 50\nnr_throttled 2\nthrottled_usec 3\n",
            0.1,
            "not throttled",
        ),
        (
            "usage_usec 100\nnr_periods 50\nnr_throttled 12\nthrottled_usec 900\n",
            0.75,
            "peer latency",
        ),
    ),
)
def test_cpu_acceptance_fails_without_kernel_throttling_or_isolation(
    after,
    peer_latency,
    reason,
):
    executor = _load_module()
    clock = FakeClock()
    runner = FakeRunner(executor, clock, peer_latency=peer_latency)
    reads = iter(
        (
            "0::/system.slice/docker-acceptance.scope\n",
            "usage_usec 1\nnr_periods 1\nnr_throttled 2\nthrottled_usec 3\n",
            after,
        )
    )

    result = executor.run_cpu_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        clock=clock,
        sleeper=clock.advance,
        read_text=lambda _path: next(reads),
    )

    assert result["status"] == "failed"
    assert reason in result["reason"]


def test_cpu_acceptance_rejects_cgroup_traversal():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeRunner(executor, clock)

    with pytest.raises(ValueError, match="cgroup path"):
        executor.run_cpu_check(
            _plan(),
            docker_executable="/usr/bin/docker",
            runner=runner,
            clock=clock,
            sleeper=clock.advance,
            read_text=lambda _path: "0::/../../etc\n",
        )


class FakeMemoryRunner:
    def __init__(
        self,
        executor,
        clock: FakeClock,
        *,
        signal: str = "SIGKILL",
        peer_latency: float = 0.1,
        stale_marker: bool = False,
    ):
        self._executor = executor
        self._clock = clock
        self._signal = signal
        self._peer_latency = peer_latency
        self._stale_marker = stale_marker
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, timeout):
        command = tuple(argv)
        self.commands.append(command)
        if command[1:3] == ("exec", "-d"):
            return self._executor.CommandResult(0, "", "")
        if command[1:3] == ("info", "--format"):
            self._clock.advance(0.05)
            return self._executor.CommandResult(0, "27.0.0\n", "")
        if command[1] == "exec" and command[2] == "c" * 64:
            self._clock.advance(self._peer_latency)
            return self._executor.CommandResult(0, "ok", "")
        if (
            command[1] == "exec"
            and command[2] == "a" * 64
            and "process.exit(fs.existsSync" in command[5]
        ):
            return self._executor.CommandResult(
                0 if self._stale_marker else 3,
                "",
                "",
            )
        if (
            command[1] == "exec"
            and command[2] == "a" * 64
            and "existsSync" in command[5]
        ):
            return self._executor.CommandResult(
                0,
                (
                    '{"exit_code":null,"signal":"'
                    + self._signal
                    + '","timed_out":false,'
                    '"reported_limit_not_enforced":false}'
                ),
                "",
            )
        if command[1] == "exec" and command[2] == "a" * 64:
            return self._executor.CommandResult(0, "ok", "")
        if command[1:3] == ("inspect", "--format"):
            return self._executor.CommandResult(0, "true\n", "")
        raise AssertionError(f"unexpected command: {command}")


def _memory_reads(*, oom_kill_after: int = 5):
    after = (
        "low 0\nhigh 2\nmax 3\noom 4\n"
        f"oom_kill {oom_kill_after}\n"
    )
    return itertools.chain(
        (
            "0::/system.slice/docker-acceptance.scope\n",
            f"{1536 * 1024**2}\n",
            f"{2 * 1024**3}\n",
            "0\n",
            "low 0\nhigh 1\nmax 2\noom 3\noom_kill 4\n",
            after,
        ),
        itertools.repeat(after),
    )


def test_memory_acceptance_proves_kernel_oom_and_peer_isolation():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeMemoryRunner(executor, clock)
    reads = _memory_reads()

    result = executor.run_memory_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        clock=clock,
        sleeper=clock.advance,
        read_text=lambda _path: next(reads),
    )

    assert result["id"] == "R41"
    assert result["status"] == "passed"
    assert result["evidence"]["memory_high_events_delta"] == 1
    assert result["evidence"]["memory_oom_kill_events_delta"] == 1
    assert result["evidence"]["workload_signal"] == "SIGKILL"
    assert result["evidence"]["target_and_peer_remained_running"] is True
    start = next(
        command for command in runner.commands if command[1:3] == ("exec", "-d")
    )
    assert start[:5] == (
        "/usr/bin/docker",
        "exec",
        "-d",
        "a" * 64,
        "node",
    )
    assert not any(item in {"sh", "bash", "zsh"} for item in start)


def test_memory_probe_uses_bounded_parallel_workers_and_reports_no_limit():
    executor = _load_module()
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the real memory probe contract")

    completed = subprocess.run(
        (node, "-e", executor._MEMORY_CHILD, str(8 * 1024**2)),
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
    )

    assert completed.returncode == 3, completed.stderr
    assert executor._MEMORY_WORKER_COUNT == 8


@pytest.mark.parametrize(
    ("signal", "oom_kill_after", "reason"),
    (
        ("SIGABRT", 5, "SIGKILL"),
        ("SIGKILL", 4, "oom_kill"),
    ),
)
def test_memory_acceptance_fails_without_cgroup_oom_kill(
    signal,
    oom_kill_after,
    reason,
):
    executor = _load_module()
    clock = FakeClock()
    runner = FakeMemoryRunner(executor, clock, signal=signal)
    reads = _memory_reads(oom_kill_after=oom_kill_after)

    result = executor.run_memory_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        clock=clock,
        sleeper=clock.advance,
        read_text=lambda _path: next(reads),
    )

    assert result["status"] == "failed"
    assert reason in result["reason"]


def test_memory_acceptance_rejects_a_stale_marker_before_workload():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeMemoryRunner(executor, clock, stale_marker=True)
    reads = _memory_reads()

    with pytest.raises(ValueError, match="already exists"):
        executor.run_memory_check(
            _plan(),
            docker_executable="/usr/bin/docker",
            runner=runner,
            clock=clock,
            sleeper=clock.advance,
            read_text=lambda _path: next(reads),
        )

    assert not any(command[1:3] == ("exec", "-d") for command in runner.commands)


class FakePidRunner:
    def __init__(self, executor, *, denied: bool = True):
        self._executor = executor
        self._denied = denied
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, timeout):
        command = tuple(argv)
        self.commands.append(command)
        if command[1:3] == ("inspect", "--format"):
            return self._executor.CommandResult(0, "true\n", "")
        if command[1] == "exec" and command[2] == "a" * 64 and "child_process" in command[5]:
            return self._executor.CommandResult(
                0,
                '{"spawned":231,"denied":'
                + ("true" if self._denied else "false")
                + ',"error_code":"EAGAIN","cleaned":231}',
                "",
            )
        if command[1] == "exec" and command[2] in {"a" * 64, "c" * 64}:
            return self._executor.CommandResult(0, "ok", "")
        raise AssertionError(f"unexpected command: {command}")


def test_pid_acceptance_proves_cgroup_denial_and_peer_survival():
    executor = _load_module()
    runner = FakePidRunner(executor)
    reads = iter(
        (
            "0::/system.slice/docker-acceptance.scope\n",
            "max 1\n",
            "max 3\n",
        )
    )

    result = executor.run_pid_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        read_text=lambda _path: next(reads),
    )

    assert result["id"] == "R42"
    assert result["status"] == "passed"
    assert result["evidence"]["pids_events_max_delta"] == 2
    assert result["evidence"]["spawn_error_code"] == "EAGAIN"
    assert result["evidence"]["spawned_processes"] == 231
    assert result["evidence"]["cleaned_processes"] == 231
    probe = runner.commands[0]
    assert probe[:4] == (
        "/usr/bin/docker",
        "exec",
        "a" * 64,
        "node",
    )
    assert not any(item in {"sh", "bash", "zsh"} for item in probe)


def test_pid_acceptance_fails_when_kernel_does_not_record_limit_hit():
    executor = _load_module()
    runner = FakePidRunner(executor, denied=False)
    reads = iter(
        (
            "0::/system.slice/docker-acceptance.scope\n",
            "max 1\n",
            "max 1\n",
        )
    )

    result = executor.run_pid_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        read_text=lambda _path: next(reads),
    )

    assert result["status"] == "failed"
    assert "pids.max" in result["reason"]


class FakeIoRunner:
    def __init__(
        self,
        executor,
        clock: FakeClock,
        *,
        overspeed: bool = False,
        peer_latency: float = 0.1,
        stale_path: bool = False,
    ):
        self._executor = executor
        self._clock = clock
        self._overspeed = overspeed
        self._peer_latency = peer_latency
        self._stale_path = stale_path
        self._workloads: list[tuple[int, int]] = []
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, timeout):
        command = tuple(argv)
        self.commands.append(command)
        if command[1:3] == ("exec", "-d"):
            self._workloads.append((int(command[-2]), int(command[-1])))
            return self._executor.CommandResult(0, "", "")
        if command[1] == "exec" and command[2] == "c" * 64:
            self._clock.advance(self._peer_latency)
            return self._executor.CommandResult(0, "ok", "")
        if (
            command[1] == "exec"
            and command[2] == "a" * 64
            and "process.exit(fs.existsSync" in command[5]
        ):
            return self._executor.CommandResult(
                0 if self._stale_path else 3,
                "",
                "",
            )
        if (
            command[1] == "exec"
            and command[2] == "a" * 64
            and command[3] == "node"
        ):
            total, block_size = self._workloads[-1]
            operations = (total + block_size - 1) // block_size
            if len(self._workloads) == 1:
                seconds = total / 1_000_000
            else:
                seconds = operations / 500
            if self._overspeed:
                seconds /= 2
            return self._executor.CommandResult(
                0,
                (
                    '{"bytes_written":'
                    f"{total},\"operations\":{operations},"
                    f'"duration_ns":{int(seconds * 1_000_000_000)}}}'
                ),
                "",
            )
        if command[1] == "exec" and command[3:5] == ("rm", "-f"):
            return self._executor.CommandResult(0, "", "")
        if command[1:3] == ("inspect", "--format"):
            return self._executor.CommandResult(0, "true\n", "")
        raise AssertionError(f"unexpected command: {command}")


def test_io_acceptance_proves_bps_iops_limits_and_peer_latency():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeIoRunner(executor, clock)

    result = executor.run_io_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        clock=clock,
        sleeper=clock.advance,
    )

    assert result["id"] == "R44"
    assert result["status"] == "passed"
    assert result["evidence"]["measured_write_bps"] == 1_000_000
    assert result["evidence"]["measured_write_iops"] == 500
    assert result["evidence"]["write_bps_probe_block_size"] == 4096
    assert result["evidence"]["maximum_peer_latency_ms"] <= 500
    assert result["evidence"]["temporary_files_removed"] is True
    starts = [command for command in runner.commands if command[1:3] == ("exec", "-d")]
    assert len(starts) == 2
    assert all(not any(item in {"sh", "bash", "zsh"} for item in command) for command in starts)
    assert "'oflag=direct'" in executor._IO_PROBE
    assert "'conv=fsync,excl'" in executor._IO_PROBE
    assert "oflag=direct,excl" not in executor._IO_PROBE


def test_io_acceptance_fails_when_measured_throughput_exceeds_limit():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeIoRunner(executor, clock, overspeed=True)

    result = executor.run_io_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
        clock=clock,
        sleeper=clock.advance,
    )

    assert result["status"] == "failed"
    assert "write BPS" in result["reason"]


def test_io_acceptance_rejects_stale_files_before_writing():
    executor = _load_module()
    clock = FakeClock()
    runner = FakeIoRunner(executor, clock, stale_path=True)

    with pytest.raises(ValueError, match="already exists"):
        executor.run_io_check(
            _plan(),
            docker_executable="/usr/bin/docker",
            runner=runner,
            clock=clock,
            sleeper=clock.advance,
        )

    assert not any(command[1:3] == ("exec", "-d") for command in runner.commands)


def test_io_acceptance_rejects_limits_that_need_an_unbounded_bps_block() -> None:
    executor = _load_module()
    plan = _plan()
    plan["targets"][0]["limits"]["io"]["BlkioDeviceWriteBps"]["rate"] = (
        1024 * 1024 * 1024
    )
    plan["targets"][0]["limits"]["io"]["BlkioDeviceWriteIOps"]["rate"] = 1

    with pytest.raises(ValueError, match="cannot be independently measured"):
        executor.run_io_check(
            plan,
            docker_executable="/usr/bin/docker",
            runner=FakeIoRunner(executor, FakeClock()),
        )


class FakeEgressRunner:
    def __init__(self, executor, *, allow_denied_target: bool = False):
        self._executor = executor
        self._allow_denied_target = allow_denied_target
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, timeout):
        command = tuple(argv)
        self.commands.append(command)
        if command[1] == "exec" and command[2] == "a" * 64:
            denied_status = 200 if self._allow_denied_target else 403
            return self._executor.CommandResult(
                0,
                (
                    '{"upload_status":204,"uploaded_bytes":20000000,'
                    '"duration_ns":20000000000,"denied_statuses":{'
                    f'"private_control_plane":{denied_status},'
                    '"lateral_scan":403,"mining_pool":403},'
                    '"connection_limit_status":403,"held_connections":16,'
                    '"cleaned_connections":16}'
                ),
                "",
            )
        if command[1] == "exec" and command[2] == "c" * 64:
            return self._executor.CommandResult(0, "ok", "")
        if command[1:3] == ("inspect", "--format"):
            return self._executor.CommandResult(0, "true\n", "")
        raise AssertionError(f"unexpected command: {command}")


def test_egress_acceptance_proves_bps_connection_and_deny_isolation():
    executor = _load_module()
    runner = FakeEgressRunner(executor)

    result = executor.run_egress_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
    )

    assert result["id"] == "R45"
    assert result["status"] == "passed"
    assert result["evidence"]["measured_egress_bps"] == 1_000_000
    assert result["evidence"]["connection_limit_status"] == 403
    assert set(result["evidence"]["denied_statuses"]) == {
        "private_control_plane",
        "lateral_scan",
        "mining_pool",
    }
    probe = runner.commands[0]
    assert probe[:4] == (
        "/usr/bin/docker",
        "exec",
        "a" * 64,
        "node",
    )
    assert not any(item in {"sh", "bash", "zsh"} for item in probe)


def test_egress_acceptance_fails_if_a_denied_category_is_reachable():
    executor = _load_module()
    runner = FakeEgressRunner(executor, allow_denied_target=True)

    result = executor.run_egress_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
    )

    assert result["status"] == "failed"
    assert "private_control_plane" in result["reason"]


class FakeR43Runner:
    def __init__(self, executor, *, complete_write: bool = True):
        self._executor = executor
        self._complete_write = complete_write
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, timeout):
        command = tuple(argv)
        self.commands.append(command)
        if command[1:3] == ("volume", "inspect"):
            return self._executor.CommandResult(
                0,
                '{"Name":"sm-ws-volume-123e4567-e89b-12d3-a456-426614174090",'
                '"Driver":"local","Options":null,"Labels":{'
                '"sm.workspace.managed":"true",'
                f'"sm.workspace.id":"{WORKSPACE_A}",'
                '"sm.workspace.volume_id":"123e4567-e89b-12d3-a456-426614174090"}}',
                "",
            )
        if (
            command[1] == "exec"
            and command[2] == "a" * 64
            and "hard_quota_claimed" in command[5]
        ):
            return self._executor.CommandResult(
                0,
                (
                    '{"logical_bytes_written":'
                    + ("8388608" if self._complete_write else "4194304")
                    + ',"inode_files":256,"persistent_directories_covered":4,'
                    '"hard_quota_claimed":false,'
                    '"sentinel_hashes_unchanged":true,"cleanup_verified":true}'
                ),
                "",
            )
        if command[1] == "exec" and command[2] in {"a" * 64, "c" * 64}:
            return self._executor.CommandResult(0, "ok", "")
        if command[1:3] == ("inspect", "--format"):
            return self._executor.CommandResult(0, "true\n", "")
        raise AssertionError(f"unexpected command: {command}")


def test_r43_proves_bounded_named_volume_behavior_without_claiming_hard_quota():
    executor = _load_module()
    runner = FakeR43Runner(executor)

    result = executor.run_r43_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
    )

    assert result["id"] == "R43"
    assert result["status"] == "passed"
    assert result["evidence"]["logical_bytes_written"] == 8 * 1024**2
    assert result["evidence"]["inode_files"] == 256
    assert result["evidence"]["hard_quota_claimed"] is False
    assert result["evidence"]["cleanup_verified"] is True
    assert result["evidence"]["scope"] == "runtime_named_volume_behavior"
    assert result["evidence"]["application_admission_gate"]["status"] == (
        "required_separately"
    )
    assert result["evidence"]["workspace_volume"]["host_bind_absent"] is True
    probe = runner.commands[1]
    assert probe[:4] == (
        "/usr/bin/docker",
        "exec",
        "a" * 64,
        "node",
    )
    assert not any(item in {"sh", "bash", "zsh"} for item in probe)


def test_r43_fails_closed_when_bounded_workspace_write_is_incomplete():
    executor = _load_module()
    runner = FakeR43Runner(executor, complete_write=False)

    result = executor.run_r43_check(
        _plan(),
        docker_executable="/usr/bin/docker",
        runner=runner,
    )

    assert result["status"] == "failed"
    assert "logical write" in result["reason"]


def test_r43_rejects_non_default_or_mislabelled_named_volume():
    executor = _load_module()
    runner = FakeR43Runner(executor)
    original = runner.run

    def invalid_volume(argv, *, timeout):
        if tuple(argv)[1:3] == ("volume", "inspect"):
            return executor.CommandResult(
                0,
                '{"Name":"sm-ws-volume-123e4567-e89b-12d3-a456-426614174090",'
                '"Driver":"local","Options":{"device":"/srv/unsafe"},'
                '"Labels":{}}',
                "",
            )
        return original(argv, timeout=timeout)

    runner.run = invalid_volume
    with pytest.raises(ValueError, match="identity"):
        executor.run_r43_check(
            _plan(),
            docker_executable="/usr/bin/docker",
            runner=runner,
        )


def test_r43_rejects_runtime_workload_error_and_is_exposed_as_a_cli_choice(capsys):
    executor = _load_module()

    with pytest.raises(ValueError, match="failed inside the Runtime"):
        executor._r43_marker(
            '{"error":"owned workload cleanup failed"}',
            expected_written_bytes=8 * 1024**2,
            expected_inode_files=256,
        )
    with pytest.raises(SystemExit, match="0"):
        executor.main(["--help"])

    assert "R43" in capsys.readouterr().out


def test_r43_probe_contains_no_filesystem_hard_quota_success_condition():
    executor = _load_module()

    assert "byte_enospc" not in executor._R43_PROBE
    assert "inode_enospc" not in executor._R43_PROBE
    assert "cross_directory_enospc" not in executor._R43_PROBE
