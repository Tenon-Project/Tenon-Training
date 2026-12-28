from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from .test_managed_volume_contracts import (
    MAINTENANCE_ID,
    VOLUME_ID,
    WORKSPACE_ID,
)


BYTES_LIMIT = 64 * 1024**2
INODES_LIMIT = 4096
AGENT_IMAGE = "registry.example.com/runtime-agent@sha256:" + "a" * 64


def _layout(tmp_path: Path):
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout

    return ManagedVolumeLayout.from_data_root(tmp_path / "runtime")


def _geometry():
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeGeometry

    return ManagedVolumeGeometry(
        bytes_logical_limit=BYTES_LIMIT,
        inodes_logical_limit=INODES_LIMIT,
    )


def _helper_result(request):
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeHelperResult,
    )

    states = {
        "create": ("formatted", ""),
        "attach": ("mounted", "/dev/loop7"),
        "verify": ("verified", request.loop_device),
        "sync": ("synced", request.loop_device),
        "detach": ("detached", ""),
    }
    state, loop_device = states[request.action]
    return ManagedVolumeHelperResult.from_json(
        {
            "schema_version": 2,
            "action": request.action,
            "maintenance_id": request.maintenance_id,
            "workspace_id": request.workspace_id,
            "volume_id": request.volume_id,
            "format_version": "managed-volume.v1",
            "image_path": request.image_path,
            "mount_path": request.mount_path,
            "bytes_logical_limit": request.bytes_logical_limit,
            "inodes_logical_limit": request.inodes_logical_limit,
            "loop_device": loop_device,
            "filesystem_uuid": request.volume_id,
            "state": state,
        }
    )


class FakeDockerRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.request_payloads: list[dict[str, object]] = []

    def run(self, argv, *, timeout):
        from workspace_runtime_agent.managed_volume_backend import DockerCommandResult
        from workspace_runtime_agent.managed_volume_contracts import (
            ManagedVolumeHelperRequest,
        )

        normalized = tuple(argv)
        self.calls.append(normalized)
        assert timeout == 120
        request_path = Path(normalized[-1])
        payload = json.loads(request_path.read_text(encoding="utf-8"))
        self.request_payloads.append(payload)
        request = ManagedVolumeHelperRequest.from_json(payload)
        return DockerCommandResult(
            returncode=0,
            stdout=json.dumps(_helper_result(request).to_json()),
            stderr="",
        )


class FakeHelper:
    def __init__(self) -> None:
        self.requests = []
        self.fail_action = ""
        self.inspect_loop = ""

    def run(self, request):
        from workspace_runtime_agent.managed_volume_contracts import (
            ManagedVolumeHelperResult,
        )

        self.requests.append(request)
        if request.action == self.fail_action:
            raise RuntimeError("helper failed with secret stderr")
        if request.action == "attach":
            Path(request.mount_path).mkdir(parents=True, exist_ok=True)
        if request.action == "inspect":
            return ManagedVolumeHelperResult.from_json(
                {
                    "schema_version": 2,
                    "action": "inspect",
                    "maintenance_id": request.maintenance_id,
                    "workspace_id": request.workspace_id,
                    "volume_id": request.volume_id,
                    "format_version": "managed-volume.v1",
                    "image_path": request.image_path,
                    "mount_path": request.mount_path,
                    "bytes_logical_limit": request.bytes_logical_limit,
                    "inodes_logical_limit": request.inodes_logical_limit,
                    "loop_device": self.inspect_loop,
                    "filesystem_uuid": request.volume_id,
                    "state": "mounted" if self.inspect_loop else "detached",
                }
            )
        return _helper_result(request)


class FakeNamedVolumeManager:
    def __init__(self) -> None:
        self.volumes: set[str] = set()
        self.operations: list[tuple[str, str]] = []
        self.measurement = (1234, 1536, 17)

    @staticmethod
    def name(record) -> str:
        return f"sm-ws-volume-{record.volume_id}"

    def ensure(self, record) -> str:
        name = self.name(record)
        self.operations.append(("ensure", name))
        self.volumes.add(name)
        return name

    def verify(self, record) -> None:
        name = self.name(record)
        self.operations.append(("verify", name))
        if name not in self.volumes:
            from workspace_runtime_agent.managed_volume_backend import (
                ManagedVolumeBackendError,
            )

            raise ManagedVolumeBackendError("managed Docker volume identity differs")

    def remove(self, record) -> None:
        self.verify(record)
        name = self.name(record)
        self.operations.append(("remove", name))
        self.volumes.remove(name)

    def remove_if_present(self, record) -> bool:
        name = self.name(record)
        self.operations.append(("remove_if_present", name))
        if name not in self.volumes:
            return False
        self.remove(record)
        return True

    def import_from_directory(self, record, *, operation_id, source) -> None:
        self.verify(record)
        assert operation_id == MAINTENANCE_ID
        assert source.is_absolute() and source.is_dir()
        self.operations.append(("import", self.name(record)))

    def initialize_workspace(self, record) -> None:
        self.verify(record)
        self.operations.append(("initialize", self.name(record)))

    def measure(self, record):
        from workspace_runtime_agent.managed_volume_backend import (
            ManagedVolumeMeasurement,
        )

        self.verify(record)
        self.operations.append(("measure", self.name(record)))
        logical_bytes, physical_bytes, inodes = self.measurement
        return ManagedVolumeMeasurement(
            logical_bytes_used=logical_bytes,
            physical_bytes_used=physical_bytes,
            inodes_used=inodes,
        )


class UuidSequence:
    def __init__(self, *values: str) -> None:
        self._values = iter(values)

    def __call__(self):
        return UUID(next(self._values))


def _backend(
    tmp_path: Path,
    helper: FakeHelper | None = None,
    *,
    docker_volume_manager: object | None = None,
):
    from workspace_runtime_agent.managed_volume_backend import (
        PortableManagedVolumeBackend,
    )

    return PortableManagedVolumeBackend(
        layout=_layout(tmp_path),
        helper=helper or FakeHelper(),
        docker_volume_manager=docker_volume_manager,
        clock=lambda: 1_789_000_000,
        uuid_factory=UuidSequence(
            VOLUME_ID,
            MAINTENANCE_ID,
            "123e4567-e89b-12d3-a456-426614174003",
            "123e4567-e89b-12d3-a456-426614174004",
            "123e4567-e89b-12d3-a456-426614174005",
            "123e4567-e89b-12d3-a456-426614174006",
            "123e4567-e89b-12d3-a456-426614174007",
            "123e4567-e89b-12d3-a456-426614174008",
            "123e4567-e89b-12d3-a456-426614174009",
            "123e4567-e89b-12d3-a456-426614174010",
        ),
    )


def test_docker_helper_uses_same_digest_narrow_flags_and_cleans_request(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import (
        DockerManagedVolumeHelper,
    )
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeHelperRequest,
    )

    layout = _layout(tmp_path)
    runner = FakeDockerRunner()
    helper = DockerManagedVolumeHelper(
        docker_executable="/usr/bin/docker",
        image_reference=AGENT_IMAGE,
        layout=layout,
        runner=runner,
    )
    request = ManagedVolumeHelperRequest.from_json(
        {
            "schema_version": 2,
            "action": "create",
            "maintenance_id": MAINTENANCE_ID,
            "data_root": str(layout.data_root),
            "workspace_id": WORKSPACE_ID,
            "volume_id": VOLUME_ID,
            "image_path": str(layout.image_path(VOLUME_ID)),
            "mount_path": str(layout.mount_path(WORKSPACE_ID)),
            "bytes_logical_limit": BYTES_LIMIT,
            "inodes_logical_limit": INODES_LIMIT,
            "uid": 1000,
            "gid": 1000,
            "loop_device": "",
            "read_only": False,
        }
    )

    assert helper.run(request) == _helper_result(request)

    argv = runner.calls[0]
    assert argv[:3] == ("/usr/bin/docker", "run", "--rm")
    assert "--network" in argv and "none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--cap-add=SYS_ADMIN" in argv
    assert "--cap-add=MKNOD" in argv
    assert "--cap-add=CHOWN" in argv
    assert "--cap-add=FOWNER" in argv
    assert "--cap-add=DAC_READ_SEARCH" in argv
    assert "--cap-add=DAC_OVERRIDE" in argv
    assert "--device=/dev/loop-control:/dev/loop-control:rwm" in argv
    assert "--device-cgroup-rule=b 7:* rwm" in argv
    assert f"type=bind,src={layout.data_root},dst={layout.data_root}" in argv
    assert AGENT_IMAGE in argv
    assert "/var/run/docker.sock" not in " ".join(argv)
    assert "--label=sm.workspace.managed=true" in argv
    assert f"--label=sm.workspace.maintenance_id={MAINTENANCE_ID}" in argv
    assert not layout.maintenance_path(MAINTENANCE_ID).exists()


def test_docker_helper_accepts_exact_local_image_id_for_canary_only(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import (
        DockerManagedVolumeHelper,
    )

    helper = DockerManagedVolumeHelper(
        docker_executable="/usr/bin/docker",
        image_reference="sha256:" + "b" * 64,
        layout=_layout(tmp_path),
        runner=FakeDockerRunner(),
    )

    assert helper._image == "sha256:" + "b" * 64


def test_docker_helper_accepts_the_runtime_policy_docker_path(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import (
        DockerManagedVolumeHelper,
    )

    helper = DockerManagedVolumeHelper(
        docker_executable="/usr/local/bin/docker",
        image_reference=AGENT_IMAGE,
        layout=_layout(tmp_path),
        runner=FakeDockerRunner(),
    )

    assert helper._docker == "/usr/local/bin/docker"


def test_subprocess_runner_accepts_the_runtime_policy_docker_path(monkeypatch):
    import subprocess

    from workspace_runtime_agent import managed_volume_backend

    monkeypatch.setattr(
        managed_volume_backend.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=args[0], returncode=0, stdout=b"", stderr=b""
        ),
    )

    result = managed_volume_backend.SubprocessDockerCommandRunner().run(
        ("/usr/local/bin/docker", "version"),
        timeout=1,
    )

    assert result.returncode == 0


def test_docker_named_volume_manager_registers_an_unconfigured_docker_volume():
    from workspace_runtime_agent.managed_volume_backend import (
        DockerCommandResult,
        DockerNamedVolumeManager,
    )
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeRecord,
    )

    record = ManagedVolumeRecord.from_json({
        "schema_version": 2,
        "format_version": "managed-volume.v1",
        "workspace_id": WORKSPACE_ID,
        "volume_id": VOLUME_ID,
        "image_name": f"{VOLUME_ID}.img",
        "mount_name": WORKSPACE_ID,
        "bytes_logical_limit": BYTES_LIMIT,
        "inodes_logical_limit": INODES_LIMIT,
        "uid": 1000,
        "gid": 1000,
        "writer_epoch": 0,
        "loop_device": "",
        "read_only": False,
        "state": "formatted",
        "updated_at": 1,
    })
    manager = DockerNamedVolumeManager(
        docker_executable="/usr/local/bin/docker",
        scanner_image=AGENT_IMAGE,
    )
    name = manager.name(record)

    class Runner:
        def __init__(self):
            self.calls = []

        def run(self, argv, *, timeout):
            self.calls.append(tuple(argv))
            if argv[2] == "create":
                return DockerCommandResult(0, f"{name}\n", "")
            if argv[2] == "ls":
                return DockerCommandResult(0, f"{name}\n", "")
            if argv[2] == "rm":
                return DockerCommandResult(0, f"{name}\n", "")
            if argv[1] == "run":
                return DockerCommandResult(
                    0,
                    json.dumps({
                        "logical_bytes_used": 1234,
                        "physical_bytes_used": 1536,
                        "inodes_used": 17,
                    }),
                    "",
                )
            return DockerCommandResult(0, json.dumps({
                "Labels": {
                    "sm.workspace.managed": "true",
                    "sm.workspace.id": record.workspace_id,
                    "sm.workspace.volume_id": record.volume_id,
                },
                "Options": {},
            }), "")

    runner = Runner()
    manager._runner = runner

    assert manager.ensure(record) == name
    argv = runner.calls[0]
    assert argv[:3] == ("/usr/local/bin/docker", "volume", "create")
    assert "--driver" not in argv
    assert "--opt" not in argv
    assert "loop" not in " ".join(argv)
    assert "rshared" not in " ".join(argv)
    assert runner.calls[1][0:3] == ("/usr/local/bin/docker", "volume", "inspect")

    usage = manager.measure(record)

    assert usage.logical_bytes_used == 1234
    assert usage.physical_bytes_used == 1536
    assert usage.inodes_used == 17
    scanner = runner.calls[-1]
    assert scanner[:3] == ("/usr/local/bin/docker", "run", "--rm")
    assert "--network=none" in scanner
    assert "--read-only" in scanner
    assert "--cap-drop=ALL" in scanner
    assert "--cap-add=DAC_READ_SEARCH" in scanner
    assert "readonly" in scanner[scanner.index("--mount") + 1]

    manager.initialize_workspace(record)

    initializer = next(
        call for call in runner.calls
        if call[1] == "run" and "--cap-add=CHOWN" in call
    )
    assert "--network=none" in initializer
    assert "--read-only" in initializer
    assert "--cap-drop=ALL" in initializer
    assert "--cap-add=DAC_OVERRIDE" in initializer
    assert "--cap-add=FOWNER" in initializer
    assert "type=bind" not in " ".join(initializer)
    assert "loop" not in " ".join(initializer)
    assert "readonly" not in initializer[initializer.index("--mount") + 1]

    assert manager.remove_if_present(record) is True
    assert runner.calls[-3][0:3] == (
        "/usr/local/bin/docker",
        "volume",
        "ls",
    )
    assert runner.calls[-2][0:3] == (
        "/usr/local/bin/docker",
        "volume",
        "inspect",
    )
    assert runner.calls[-1][0:3] == (
        "/usr/local/bin/docker",
        "volume",
        "rm",
    )


def test_volume_usage_scanner_counts_unique_inodes_without_following_symlinks(
    tmp_path,
):
    from workspace_runtime_agent.managed_volume_backend import _VOLUME_USAGE_SCANNER

    root = tmp_path / "workspace"
    root.mkdir()
    content = b"logical-volume-content"
    source = root / "payload.bin"
    source.write_bytes(content)
    os.link(source, root / "payload-hardlink.bin")
    (root / "payload-symlink.bin").symlink_to(source.name)
    script = _VOLUME_USAGE_SCANNER.replace(
        "root='/workspace'",
        f"root={str(root)!r}",
        1,
    )

    completed = subprocess.run(
        (sys.executable, "-c", f"exec({script!r})"),
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    usage = json.loads(completed.stdout)
    assert usage == {
        "logical_bytes_used": len(content) + len(source.name),
        "physical_bytes_used": usage["physical_bytes_used"],
        "inodes_used": 3,
    }
    assert usage["physical_bytes_used"] >= 0
    assert usage["physical_bytes_used"] % 512 == 0


def test_volume_usage_scanner_handles_runtime_special_files(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import _VOLUME_USAGE_SCANNER

    root = tmp_path / "workspace"
    root.mkdir()
    os.mkfifo(root / "runtime.fifo")
    script = _VOLUME_USAGE_SCANNER.replace(
        "root='/workspace'",
        f"root={str(root)!r}",
        1,
    )

    completed = subprocess.run(
        (sys.executable, "-c", f"exec({script!r})"),
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    usage = json.loads(completed.stdout)
    assert usage["logical_bytes_used"] == 0
    assert usage["inodes_used"] == 2


def test_named_volume_usage_is_durable_monotonic_and_retriable(tmp_path):
    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    first = backend.usage(WORKSPACE_ID)

    assert first.logical_bytes_used == 1234
    assert first.physical_bytes_used == 1536
    assert first.inodes_used == 17
    assert first.generation == 1
    assert first.measured_at == 1_789_000_000
    assert first.delivered_generation == 0
    assert backend.pending_usage(WORKSPACE_ID) == first

    restarted = _backend(tmp_path, docker_volume_manager=manager)
    assert restarted.pending_usage(WORKSPACE_ID) == first
    assert restarted.mark_usage_delivered(WORKSPACE_ID, generation=1) is True
    assert restarted.mark_usage_delivered(WORKSPACE_ID, generation=1) is False
    assert restarted.pending_usage(WORKSPACE_ID) is None

    manager.measurement = (2048, 4096, 23)
    second = restarted.usage(WORKSPACE_ID)

    assert second.generation == 2
    assert second.delivered_generation == 1
    assert second.logical_bytes_used == 2048
    assert second.physical_bytes_used == 4096
    assert second.inodes_used == 23
    assert restarted.mark_usage_delivered(WORKSPACE_ID, generation=1) is False
    assert restarted.pending_usage(WORKSPACE_ID) == second


def test_named_volume_usage_rejects_future_ack_and_corrupt_state(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError

    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.usage(WORKSPACE_ID)

    with pytest.raises(ManagedVolumeBackendError, match="generation differs"):
        backend.mark_usage_delivered(WORKSPACE_ID, generation=2)

    usage_path = _layout(tmp_path).state_path(WORKSPACE_ID) / "usage.json"
    usage_path.write_text('{"schema_version":1}', encoding="utf-8")
    with pytest.raises(ManagedVolumeBackendError, match="state is invalid"):
        backend.pending_usage(WORKSPACE_ID)


def test_pending_usage_is_empty_after_owned_volume_state_is_deleted(tmp_path):
    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)
    attachment = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.usage(WORKSPACE_ID)
    backend.detach(WORKSPACE_ID, writer_epoch=7)

    backend.delete_volume(WORKSPACE_ID, expected_volume_id=attachment.volume_id)

    assert backend.pending_usage(WORKSPACE_ID) is None


def test_docker_named_volume_backend_preserves_storage_until_explicit_delete(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError

    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)

    attachment = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    assert attachment.docker_volume_name == f"sm-ws-volume-{VOLUME_ID}"
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    assert manager.volumes == {attachment.docker_volume_name}

    resumed = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=8,
    )
    assert resumed.docker_volume_name == attachment.docker_volume_name

    with pytest.raises(ManagedVolumeBackendError, match="not disposable"):
        backend.delete_volume(WORKSPACE_ID, expected_volume_id=VOLUME_ID)
    assert manager.volumes == {attachment.docker_volume_name}
    backend.detach(WORKSPACE_ID, writer_epoch=8)
    unexpected = _layout(tmp_path).state_path(WORKSPACE_ID) / "unexpected"
    unexpected.touch()
    with pytest.raises(ManagedVolumeBackendError, match="unknown entry"):
        backend.delete_volume(WORKSPACE_ID, expected_volume_id=VOLUME_ID)
    assert manager.volumes == {attachment.docker_volume_name}
    assert backend.read_record(WORKSPACE_ID).volume_id == VOLUME_ID
    unexpected.unlink()
    backend.delete_volume(WORKSPACE_ID, expected_volume_id=VOLUME_ID)

    assert manager.volumes == set()
    assert backend.read_record(WORKSPACE_ID) is None


def test_docker_named_volume_backend_initializes_workspace_inside_the_volume(tmp_path):
    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)

    attachment = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.initialize_workspace(WORKSPACE_ID, writer_epoch=7)

    assert ("initialize", attachment.docker_volume_name) in manager.operations
    assert not attachment.mount_path.exists()


def test_docker_named_volume_reconciles_interrupted_allocation_without_host_mounts(tmp_path):
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeRecord

    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)
    _layout(tmp_path).state_path(WORKSPACE_ID).mkdir(parents=True)
    record = backend._write_record(ManagedVolumeRecord.from_json({
        "schema_version": 2,
        "format_version": "managed-volume.v1",
        "workspace_id": WORKSPACE_ID,
        "volume_id": VOLUME_ID,
        "image_name": f"{VOLUME_ID}.img",
        "mount_name": WORKSPACE_ID,
        "bytes_logical_limit": BYTES_LIMIT,
        "inodes_logical_limit": INODES_LIMIT,
        "uid": 1000,
        "gid": 1000,
        "writer_epoch": 0,
        "loop_device": "",
        "read_only": False,
        "state": "allocating",
        "updated_at": 1,
    }))

    result = backend.reconcile({})

    assert result.released_writer_workspace_ids == (WORKSPACE_ID,)
    assert manager.volumes == {f"sm-ws-volume-{record.volume_id}"}
    recovered = backend.read_record(WORKSPACE_ID)
    assert recovered is not None
    assert recovered.state == "formatted"


class SimulatedReplacementCrash(BaseException):
    pass


def _prepare_named_volume_replacement(tmp_path):
    manager = FakeNamedVolumeManager()
    backend = _backend(tmp_path, docker_volume_manager=manager)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    original = backend.read_record(WORKSPACE_ID)
    assert original is not None
    source = tmp_path / "replacement-source"
    source.mkdir()
    return manager, backend, original, source


@pytest.mark.parametrize(
    ("crash_stage", "target_is_authoritative"),
    [
        ("allocating", False),
        ("formatted", False),
        ("copied", False),
        ("swapping", False),
        ("swapped", True),
    ],
)
def test_named_volume_reconcile_recovers_each_persisted_replacement_stage(
    tmp_path,
    monkeypatch,
    crash_stage,
    target_is_authoritative,
):
    from workspace_runtime_agent import managed_volume_backend

    manager, backend, original, source = _prepare_named_volume_replacement(tmp_path)
    real_atomic_json = managed_volume_backend._atomic_json

    def crash_after_journal_write(path, payload, *, mode):
        real_atomic_json(path, payload, mode=mode)
        if path.name == "replacement.json" and payload.get("stage") == crash_stage:
            raise SimulatedReplacementCrash

    monkeypatch.setattr(
        managed_volume_backend,
        "_atomic_json",
        crash_after_journal_write,
    )
    with pytest.raises(SimulatedReplacementCrash):
        backend.replace_from_directory(
            WORKSPACE_ID,
            operation_id=MAINTENANCE_ID,
            source=source,
        )
    monkeypatch.setattr(managed_volume_backend, "_atomic_json", real_atomic_json)

    journal_path = _layout(tmp_path).state_path(WORKSPACE_ID) / "replacement.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["stage"] == crash_stage
    target_volume_id = journal["target"]["volume_id"]

    restarted = _backend(tmp_path, docker_volume_manager=manager)
    restarted.reconcile({})

    recovered = restarted.read_record(WORKSPACE_ID)
    assert recovered is not None
    expected_volume_id = target_volume_id if target_is_authoritative else original.volume_id
    assert recovered.volume_id == expected_volume_id
    assert recovered.state == "formatted"
    assert manager.volumes == {f"sm-ws-volume-{expected_volume_id}"}
    assert not journal_path.exists()


def test_named_volume_reconcile_uses_new_record_as_authority_during_swapping(
    tmp_path,
    monkeypatch,
):
    manager, backend, original, source = _prepare_named_volume_replacement(tmp_path)
    real_write_record = backend._write_record

    def crash_after_target_record(record):
        persisted = real_write_record(record)
        if record.volume_id != original.volume_id:
            raise SimulatedReplacementCrash
        return persisted

    monkeypatch.setattr(backend, "_write_record", crash_after_target_record)
    with pytest.raises(SimulatedReplacementCrash):
        backend.replace_from_directory(
            WORKSPACE_ID,
            operation_id=MAINTENANCE_ID,
            source=source,
        )

    journal_path = _layout(tmp_path).state_path(WORKSPACE_ID) / "replacement.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["stage"] == "swapping"
    target_volume_id = journal["target"]["volume_id"]

    restarted = _backend(tmp_path, docker_volume_manager=manager)
    restarted.reconcile({})

    recovered = restarted.read_record(WORKSPACE_ID)
    assert recovered is not None
    assert recovered.volume_id == target_volume_id
    assert recovered.state == "formatted"
    assert manager.volumes == {f"sm-ws-volume-{target_volume_id}"}
    assert not journal_path.exists()


def test_named_volume_reconcile_retries_cleanup_after_old_volume_was_removed(
    tmp_path,
    monkeypatch,
):
    manager, backend, original, source = _prepare_named_volume_replacement(tmp_path)
    real_remove = manager.remove

    def crash_after_old_volume_remove(record):
        real_remove(record)
        if record.volume_id == original.volume_id:
            raise SimulatedReplacementCrash

    monkeypatch.setattr(manager, "remove", crash_after_old_volume_remove)
    with pytest.raises(SimulatedReplacementCrash):
        backend.replace_from_directory(
            WORKSPACE_ID,
            operation_id=MAINTENANCE_ID,
            source=source,
        )
    monkeypatch.setattr(manager, "remove", real_remove)

    journal_path = _layout(tmp_path).state_path(WORKSPACE_ID) / "replacement.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    assert journal["stage"] == "swapped"
    target_volume_id = journal["target"]["volume_id"]
    assert f"sm-ws-volume-{original.volume_id}" not in manager.volumes

    restarted = _backend(tmp_path, docker_volume_manager=manager)
    restarted.reconcile({})

    recovered = restarted.read_record(WORKSPACE_ID)
    assert recovered is not None
    assert recovered.volume_id == target_volume_id
    assert manager.volumes == {f"sm-ws-volume-{target_volume_id}"}
    assert not journal_path.exists()


def test_backend_creates_attaches_and_keeps_writer_authority_outside_mount(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)

    attachment = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    assert attachment.workspace_id == WORKSPACE_ID
    assert attachment.volume_id == VOLUME_ID
    assert attachment.mount_path == _layout(tmp_path).mount_path(WORKSPACE_ID)
    assert attachment.loop_device == "/dev/loop7"
    assert attachment.writer_epoch == 7
    assert [request.action for request in helper.requests] == ["create", "attach"]
    record_path = _layout(tmp_path).state_path(WORKSPACE_ID) / "volume.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["state"] == "ready"
    assert record["writer_epoch"] == 7
    assert record["loop_device"] == "/dev/loop7"
    assert not (attachment.mount_path / ".runtime-writer.json").exists()


def test_backend_repeats_same_epoch_by_verify_and_rejects_stale_epoch(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError

    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    first = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    assert backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    ) == first
    assert [request.action for request in helper.requests] == [
        "create",
        "attach",
        "verify",
    ]

    with pytest.raises(ManagedVolumeBackendError, match="stale"):
        backend.attach(
            geometry=_geometry(),
            workspace_id=WORKSPACE_ID,
            uid=1000,
            gid=1000,
            writer_epoch=6,
        )


def test_backend_higher_epoch_detaches_old_writer_before_new_attach(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    attachment = backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=8,
    )

    assert attachment.writer_epoch == 8
    assert [request.action for request in helper.requests] == [
        "create",
        "attach",
        "detach",
        "attach",
    ]


def test_backend_release_is_idempotent_and_never_releases_newer_writer(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError

    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    with pytest.raises(ManagedVolumeBackendError, match="newer"):
        backend.detach(WORKSPACE_ID, writer_epoch=6)
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    backend.detach(WORKSPACE_ID, writer_epoch=7)

    assert [request.action for request in helper.requests] == [
        "create",
        "attach",
        "detach",
    ]
    record = backend.read_record(WORKSPACE_ID)
    assert record is not None
    assert record.state == "formatted"
    assert record.writer_epoch == 0
    assert record.loop_device == ""


def test_backend_quarantines_helper_failure_without_granting_writer(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError

    helper = FakeHelper()
    helper.fail_action = "attach"
    backend = _backend(tmp_path, helper)

    with pytest.raises(ManagedVolumeBackendError, match="attach") as captured:
        backend.attach(
            geometry=_geometry(),
            workspace_id=WORKSPACE_ID,
            uid=1000,
            gid=1000,
            writer_epoch=7,
        )

    assert "secret stderr" not in str(captured.value)
    record = backend.read_record(WORKSPACE_ID)
    assert record is not None
    assert record.state == "quarantined"
    assert record.writer_epoch == 0
    assert backend.current_writer(WORKSPACE_ID) is None


def test_backend_reconcile_releases_only_known_orphan_writer(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )

    result = backend.reconcile({})

    assert result.released_writer_workspace_ids == (WORKSPACE_ID,)
    assert result.verified_writer_workspace_ids == ()
    assert backend.current_writer(WORKSPACE_ID) is None


def test_backend_reconcile_fails_closed_on_unknown_state_entry(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError

    backend = _backend(tmp_path)
    layout = _layout(tmp_path)
    layout.state_root.mkdir(parents=True, exist_ok=True)
    (layout.state_root / "unknown-owner").mkdir()

    with pytest.raises(ManagedVolumeBackendError, match="unknown"):
        backend.reconcile({})


def test_backend_maintenance_mount_requires_no_writer_and_detaches_in_finally(
    tmp_path,
):
    from workspace_runtime_agent.managed_volume_backend import (
        ManagedVolumeBackendError,
    )

    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    with pytest.raises(ManagedVolumeBackendError, match="writer"):
        with backend.maintenance_mount(WORKSPACE_ID, MAINTENANCE_ID):
            pass
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    helper.requests.clear()

    with pytest.raises(RuntimeError, match="body failed"):
        with backend.maintenance_mount(WORKSPACE_ID, MAINTENANCE_ID) as attachment:
            assert attachment.writer_epoch == 0
            assert attachment.loop_device == "/dev/loop7"
            raise RuntimeError("body failed")

    assert [request.action for request in helper.requests] == ["attach", "detach"]
    record = backend.read_record(WORKSPACE_ID)
    assert record is not None
    assert record.state == "formatted"
    assert record.loop_device == ""
    assert record.writer_epoch == 0


def test_docker_managed_volume_rejects_host_path_maintenance_operations(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import (
        ManagedVolumeBackendError,
    )

    backend = _backend(tmp_path, docker_volume_manager=object())

    with pytest.raises(ManagedVolumeBackendError, match="maintenance executor"):
        with backend.maintenance_mount(WORKSPACE_ID, MAINTENANCE_ID):
            pass
    with pytest.raises(ManagedVolumeBackendError, match="maintenance executor"):
        with backend.replacement_mount(WORKSPACE_ID, MAINTENANCE_ID):
            pass


def test_backend_replacement_mount_swaps_record_only_after_success(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    original = backend.read_record(WORKSPACE_ID)
    assert original is not None
    helper.requests.clear()

    with backend.replacement_mount(WORKSPACE_ID, MAINTENANCE_ID) as replacement:
        assert replacement.volume_id != original.volume_id
        assert replacement.writer_epoch == 0

    current = backend.read_record(WORKSPACE_ID)
    assert current is not None
    assert current.volume_id == replacement.volume_id
    assert current.state == "formatted"
    assert [request.action for request in helper.requests] == [
        "create",
        "attach",
        "detach",
    ]
    assert not (
        _layout(tmp_path).state_path(WORKSPACE_ID) / "replacement.json"
    ).exists()


def test_backend_replacement_failure_preserves_authoritative_record(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    original = backend.read_record(WORKSPACE_ID)
    assert original is not None

    with pytest.raises(RuntimeError, match="copy failed"):
        with backend.replacement_mount(WORKSPACE_ID, MAINTENANCE_ID):
            raise RuntimeError("copy failed")

    current = backend.read_record(WORKSPACE_ID)
    assert current is not None
    assert current.volume_id == original.volume_id
    assert current.state == "formatted"


def test_backend_geometry_change_uses_copy_and_swap_before_new_writer(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    original = backend.read_record(WORKSPACE_ID)
    assert original is not None
    helper.requests.clear()
    larger = type(_geometry())(
        bytes_logical_limit=128 * 1024**2,
        inodes_logical_limit=8192,
    )

    attachment = backend.attach(
        geometry=larger,
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=8,
    )

    current = backend.read_record(WORKSPACE_ID)
    assert current is not None
    assert current.volume_id != original.volume_id
    assert current.geometry == larger
    assert attachment.volume_id == current.volume_id
    assert attachment.writer_epoch == 8
    assert [request.action for request in helper.requests] == [
        "create",
        "attach",
        "attach",
        "detach",
        "detach",
        "attach",
    ]


def test_backend_reconcile_preserves_uncertain_replacement_images(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import (
        ManagedVolumeBackendError,
    )

    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    helper.fail_action = "attach"

    with pytest.raises(ManagedVolumeBackendError, match="attach"):
        with backend.replacement_mount(WORKSPACE_ID, MAINTENANCE_ID):
            pass

    journal = _layout(tmp_path).state_path(WORKSPACE_ID) / "replacement.json"
    assert journal.is_file()
    helper.fail_action = "inspect"
    backend.reconcile({})
    assert journal.is_file()
    record = backend.read_record(WORKSPACE_ID)
    assert record is not None
    assert record.state == "quarantined"

    helper.fail_action = ""
    backend.reconcile({})
    assert not journal.exists()
    recovered = backend.read_record(WORKSPACE_ID)
    assert recovered is not None
    assert recovered.state == "formatted"


def test_backend_reconcile_discovers_and_detaches_interrupted_attach(tmp_path):
    helper = FakeHelper()
    helper.inspect_loop = "/dev/loop9"
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    record = backend.read_record(WORKSPACE_ID)
    assert record is not None
    backend._write_record(replace(record, state="attached"))
    helper.requests.clear()

    result = backend.reconcile({})

    assert result.released_writer_workspace_ids == (WORKSPACE_ID,)
    assert [request.action for request in helper.requests] == ["inspect", "detach"]
    recovered = backend.read_record(WORKSPACE_ID)
    assert recovered is not None
    assert recovered.state == "formatted"
    assert recovered.loop_device == ""


def test_backend_reconcile_discovers_mount_hidden_behind_formatted_record(tmp_path):
    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    helper.inspect_loop = "/dev/loop9"
    helper.requests.clear()

    result = backend.reconcile({})

    assert result.released_writer_workspace_ids == (WORKSPACE_ID,)
    assert [request.action for request in helper.requests] == ["inspect", "detach"]
    recovered = backend.read_record(WORKSPACE_ID)
    assert recovered is not None
    assert recovered.state == "formatted"
    assert recovered.loop_device == ""


def test_backend_deletes_only_exact_detached_volume(tmp_path):
    from workspace_runtime_agent.managed_volume_backend import (
        ManagedVolumeBackendError,
    )

    helper = FakeHelper()
    backend = _backend(tmp_path, helper)
    backend.attach(
        geometry=_geometry(),
        workspace_id=WORKSPACE_ID,
        uid=1000,
        gid=1000,
        writer_epoch=7,
    )
    backend.detach(WORKSPACE_ID, writer_epoch=7)
    record = backend.read_record(WORKSPACE_ID)
    assert record is not None
    image = _layout(tmp_path).image_path(record.volume_id)
    image.write_bytes(b"owned canary image")
    unrelated = _layout(tmp_path).image_root / "unrelated.img"
    unrelated.write_bytes(b"preserve")
    helper.requests.clear()

    with pytest.raises(ManagedVolumeBackendError, match="identity"):
        backend.delete_volume(
            WORKSPACE_ID,
            expected_volume_id="123e4567-e89b-12d3-a456-426614174099",
        )
    backend.delete_volume(WORKSPACE_ID, expected_volume_id=record.volume_id)

    assert [request.action for request in helper.requests] == ["inspect"]
    assert backend.read_record(WORKSPACE_ID) is None
    assert not image.exists()
    assert unrelated.read_bytes() == b"preserve"
