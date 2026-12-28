from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
import os
from pathlib import Path

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174000"
VOLUME_ID = "123e4567-e89b-12d3-a456-426614174001"
MAINTENANCE_ID = "123e4567-e89b-12d3-a456-426614174002"
BYTES_LIMIT = 16 * 1024**2
INODES_LIMIT = 4096


def _request(tmp_path: Path, action: str, *, loop_device: str = ""):
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeHelperRequest,
        ManagedVolumeLayout,
    )

    layout = ManagedVolumeLayout.from_data_root(tmp_path / "runtime")
    return ManagedVolumeHelperRequest.from_json(
        {
            "schema_version": 2,
            "action": action,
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
            "loop_device": loop_device,
            "read_only": False,
        }
    )


class FakeAllocator:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, int]] = []

    def allocate(self, path: Path, size: int) -> None:
        self.calls.append((path, size))
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            if hasattr(os, "posix_fallocate"):
                os.posix_fallocate(descriptor, 0, size)
            else:
                block = b"Z" * (1024**2)
                for _ in range(size // len(block)):
                    os.write(descriptor, block)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class FakeCommands:
    def __init__(self, *, fail_name: str = "") -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail_name = fail_name

    def run(self, argv, *, timeout):
        from workspace_runtime_agent.volume_helper import HelperCommandResult

        normalized = tuple(argv)
        self.calls.append(normalized)
        name = Path(normalized[0]).name
        if name == self.fail_name:
            return HelperCommandResult(
                returncode=9,
                stdout="",
                stderr="secret-token-from-tool",
            )
        if name == "losetup" and "--find" in normalized:
            return HelperCommandResult(returncode=0, stdout="/dev/loop7\n", stderr="")
        if name == "tune2fs":
            return HelperCommandResult(
                returncode=0,
                stdout=(
                    f"Filesystem UUID:          {VOLUME_ID}\n"
                    f"Inode count:              {INODES_LIMIT}\n"
                    "Block count:              4096\n"
                    "Block size:               4096\n"
                ),
                stderr="",
            )
        if name == "findmnt":
            return HelperCommandResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "filesystems": [
                            {
                                "source": "/dev/loop7",
                                "fstype": "ext4",
                                "options": "rw,nosuid,nodev",
                                "target": normalized[-1],
                            }
                        ]
                    }
                ),
                stderr="",
            )
        return HelperCommandResult(returncode=0, stdout="", stderr="")


def _create_image(tmp_path: Path, commands: FakeCommands | None = None):
    from workspace_runtime_agent.volume_helper import execute_helper

    allocator = FakeAllocator()
    result = execute_helper(
        _request(tmp_path, "create"),
        commands=commands or FakeCommands(),
        allocator=allocator,
        syncfs=lambda _path: None,
    )
    return result, allocator


def test_create_formats_and_verifies_identity(tmp_path):
    from workspace_runtime_agent.volume_helper import execute_helper

    commands = FakeCommands()
    request = _request(tmp_path, "create")
    allocator = FakeAllocator()

    result = execute_helper(
        request,
        commands=commands,
        allocator=allocator,
        syncfs=lambda _path: None,
    )

    assert result.state == "formatted"
    assert result.volume_id == request.volume_id
    assert result.bytes_logical_limit == BYTES_LIMIT
    assert result.inodes_logical_limit == INODES_LIMIT
    assert allocator.calls == [(Path(request.image_path), BYTES_LIMIT)]
    mkfs = next(call for call in commands.calls if Path(call[0]).name == "mkfs.ext4")
    assert mkfs == (
        "/usr/sbin/mkfs.ext4",
        "-F",
        "-q",
        "-m",
        "0",
        "-N",
        str(INODES_LIMIT),
        "-U",
        VOLUME_ID,
        "-E",
        "nodiscard,lazy_itable_init=0,lazy_journal_init=0",
        request.image_path,
    )
    assert any(Path(call[0]).name == "tune2fs" for call in commands.calls)


def test_create_failure_removes_only_the_new_owned_image_and_redacts_tool_stderr(
    tmp_path,
):
    from workspace_runtime_agent.volume_helper import ManagedVolumeHelperError

    commands = FakeCommands(fail_name="mkfs.ext4")
    request = _request(tmp_path, "create")

    with pytest.raises(ManagedVolumeHelperError, match="format") as captured:
        _create_image(tmp_path, commands)

    assert "secret-token" not in str(captured.value)
    assert not Path(request.image_path).exists()


def test_attach_uses_explicit_loop_mount_and_cleans_both_on_verify_failure(tmp_path):
    from workspace_runtime_agent.volume_helper import (
        ManagedVolumeHelperError,
        execute_helper,
    )

    _create_image(tmp_path)
    commands = FakeCommands(fail_name="findmnt")
    request = _request(tmp_path, "attach")

    with pytest.raises(ManagedVolumeHelperError, match="mount verify"):
        execute_helper(
            request,
            commands=commands,
            allocator=FakeAllocator(),
            syncfs=lambda _path: None,
        )

    names = [Path(call[0]).name for call in commands.calls]
    assert names[:3] == ["tune2fs", "losetup", "mount"]
    assert "findmnt" in names
    assert "umount" in names
    assert names[-1] == "losetup"
    assert commands.calls[-1][-2:] == ("--detach", "/dev/loop7")


def test_attach_returns_verified_loop_binding(tmp_path):
    from workspace_runtime_agent.volume_helper import execute_helper

    _create_image(tmp_path)
    commands = FakeCommands()
    request = _request(tmp_path, "attach")
    ownership: list[tuple[Path, int, int]] = []

    result = execute_helper(
        request,
        commands=commands,
        allocator=FakeAllocator(),
        syncfs=lambda _path: None,
        ownership=lambda path, uid, gid: ownership.append((path, uid, gid)),
    )

    assert result.state == "mounted"
    assert result.loop_device == "/dev/loop7"
    assert ownership == [(Path(request.mount_path), 1000, 1000)]
    mount = next(call for call in commands.calls if Path(call[0]).name == "mount")
    assert mount == (
        "/usr/bin/mount",
        "-t",
        "ext4",
        "-o",
        "nosuid,nodev,discard",
        "/dev/loop7",
        request.mount_path,
    )


def test_sync_and_detach_use_syncfs_then_normal_unmount_without_lazy_flags(tmp_path):
    from workspace_runtime_agent.volume_helper import execute_helper

    _create_image(tmp_path)
    commands = FakeCommands()
    synced: list[Path] = []
    request = _request(tmp_path, "detach", loop_device="/dev/loop7")

    result = execute_helper(
        request,
        commands=commands,
        allocator=FakeAllocator(),
        syncfs=synced.append,
    )

    assert synced == [Path(request.mount_path)]
    assert result.state == "detached"
    assert result.loop_device == ""
    assert [Path(call[0]).name for call in commands.calls] == [
        "tune2fs",
        "findmnt",
        "umount",
        "losetup",
    ]
    umount = next(call for call in commands.calls if Path(call[0]).name == "umount")
    assert "-l" not in umount and "--lazy" not in umount


@pytest.mark.parametrize(
    ("associated_device", "expected_state", "expected_loop"),
    (("/dev/loop7", "mounted", "/dev/loop7"), ("", "detached", "")),
)
def test_inspect_discovers_exact_mount_or_proves_detached(
    tmp_path,
    associated_device,
    expected_state,
    expected_loop,
):
    from workspace_runtime_agent.volume_helper import (
        HelperCommandResult,
        execute_helper,
    )

    _create_image(tmp_path)

    class InspectCommands(FakeCommands):
        def run(self, argv, *, timeout):
            normalized = tuple(argv)
            if Path(normalized[0]).name == "losetup" and "--associated" in normalized:
                self.calls.append(normalized)
                output = f"{associated_device}\n" if associated_device else ""
                return HelperCommandResult(0, output, "")
            if Path(normalized[0]).name == "findmnt" and "--mountpoint" in normalized:
                self.calls.append(normalized)
                return HelperCommandResult(1, "", "")
            return super().run(normalized, timeout=timeout)

    result = execute_helper(
        _request(tmp_path, "inspect"),
        commands=InspectCommands(),
        allocator=FakeAllocator(),
        syncfs=lambda _path: None,
    )

    assert result.state == expected_state
    assert result.loop_device == expected_loop


def test_large_ext4_inode_geometry_rounds_down_without_exceeding_limit(tmp_path):
    from dataclasses import replace
    from workspace_runtime_agent.volume_helper import _format_inode_count

    request = replace(_request(tmp_path, "create"), bytes_logical_limit=20 << 30,
                      inodes_logical_limit=500000)
    assert _format_inode_count(request) == 499200


def test_sparse_image_consumes_only_written_blocks(tmp_path):
    from workspace_runtime_agent.volume_helper import (
        SparseImageAllocator, ManagedVolumeHelperError, _require_image,
    )

    allocator = SparseImageAllocator()
    image = tmp_path / "volume.img"
    size = 20 * 1024**3
    allocator.allocate(image, size)
    assert image.stat().st_size == size
    initial_blocks = image.stat().st_blocks * 512
    assert initial_blocks < 1024**2
    # Deterministic incompressible bytes: a repeated byte can consume just one
    # physical sector on a compressed filesystem such as ZFS.
    from hashlib import shake_256
    block = shake_256(b"tenon-sparse-image-written-block").digest(4096)
    with image.open("r+b") as output:
        output.seek(size - len(block))
        output.write(block)
        output.flush()
        os.fsync(output.fileno())
    # ZFS may publish physical accounting at a later transaction-group sync,
    # even after file contents are durable. Poll for that accounting, not for
    # the contents, without issuing a filesystem-wide sync.
    from time import monotonic, sleep
    deadline = monotonic() + 15
    while True:
        written_blocks = image.stat().st_blocks * 512
        assert written_blocks < 1024**2
        if written_blocks > initial_blocks and written_blocks >= len(block):
            break
        if monotonic() >= deadline:
            pytest.fail(f"physical accounting did not grow: {initial_blocks} -> {written_blocks} bytes")
        sleep(0.1)
    assert written_blocks > initial_blocks
    assert len(block) <= written_blocks < 1024**2
    with image.open("rb") as restored:
        assert restored.read(len(block)) == bytes(len(block))
        restored.seek(size - len(block))
        assert restored.read() == block
    _require_image(image, size)
    with pytest.raises(ManagedVolumeHelperError):
        _require_image(image, size + 1)
    with pytest.raises(ManagedVolumeHelperError):
        allocator.allocate(image, size)
    assert image.stat().st_size == size


def test_loop_device_nodes_follow_the_kernel_advertised_loop_indexes(tmp_path):
    from workspace_runtime_agent.volume_helper import _ensure_loop_device_nodes

    block_root = tmp_path / "sys-block"
    device_root = tmp_path / "dev"
    block_root.mkdir()
    device_root.mkdir()
    for name in ("loop0", "loop7", "nvme0n1"):
        (block_root / name).mkdir()
    created: list[tuple[str, int, int]] = []

    def fake_mknod(path: str, mode: int, device: int) -> None:
        created.append((path, mode, device))
        Path(path).touch()

    _ensure_loop_device_nodes(
        block_root=block_root,
        device_root=device_root,
        mknod=fake_mknod,
    )

    assert [Path(path).name for path, _mode, _device in created] == ["loop0", "loop7"]
    assert [os.minor(device) for _path, _mode, device in created] == [0, 7]
    assert all(os.major(device) == 7 for _path, _mode, device in created)


def test_loop_device_nodes_reject_an_existing_non_device(tmp_path):
    from workspace_runtime_agent.volume_helper import (
        ManagedVolumeHelperError,
        _ensure_loop_device_nodes,
    )

    block_root = tmp_path / "sys-block"
    device_root = tmp_path / "dev"
    block_root.mkdir()
    device_root.mkdir()
    (block_root / "loop0").mkdir()
    (device_root / "loop0").write_text("not a device", encoding="ascii")

    with pytest.raises(ManagedVolumeHelperError, match="loop device is invalid"):
        _ensure_loop_device_nodes(block_root=block_root, device_root=device_root)


def test_request_file_must_be_exact_owned_maintenance_path(tmp_path):
    from workspace_runtime_agent.volume_helper import (
        ManagedVolumeHelperError,
        load_helper_request,
    )

    request = _request(tmp_path, "create")
    maintenance = Path(request.data_root) / "maintenance" / MAINTENANCE_ID
    maintenance.mkdir(parents=True)
    maintenance.chmod(0o700)
    path = maintenance / "request.json"
    path.write_text(json.dumps(request.to_json()), encoding="utf-8")
    path.chmod(0o600)

    assert load_helper_request(path) == request

    wrong = tmp_path / "request.json"
    wrong.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    wrong.chmod(0o600)
    with pytest.raises(ManagedVolumeHelperError, match="maintenance"):
        load_helper_request(wrong)

    link = maintenance / "linked.json"
    link.symlink_to(path)
    with pytest.raises(ManagedVolumeHelperError, match="request file"):
        load_helper_request(link)


def test_request_file_accepts_the_host_owner_not_the_helper_container_uid(
    tmp_path,
    monkeypatch,
):
    from workspace_runtime_agent import volume_helper

    request = _request(tmp_path, "create")
    maintenance = Path(request.data_root) / "maintenance" / MAINTENANCE_ID
    maintenance.mkdir(parents=True)
    maintenance.chmod(0o700)
    path = maintenance / "request.json"
    path.write_text(json.dumps(request.to_json()), encoding="utf-8")
    path.chmod(0o600)

    # The helper container runs as root while the host Agent can be unprivileged.
    helper_uid = os.geteuid() + 1
    monkeypatch.setattr(volume_helper.os, "geteuid", lambda: helper_uid)

    assert volume_helper.load_helper_request(path) == request


def test_request_file_rejects_a_different_maintenance_directory_owner(
    tmp_path, monkeypatch
):
    from workspace_runtime_agent import volume_helper
    from workspace_runtime_agent.volume_helper import ManagedVolumeHelperError

    request = _request(tmp_path, "create")
    maintenance = Path(request.data_root) / "maintenance" / MAINTENANCE_ID
    maintenance.mkdir(parents=True)
    maintenance.chmod(0o700)
    path = maintenance / "request.json"
    path.write_text(json.dumps(request.to_json()), encoding="utf-8")
    path.chmod(0o600)
    real_stat = volume_helper.Path.stat

    class DifferentOwner:
        st_mode = real_stat(maintenance).st_mode
        st_uid = real_stat(maintenance).st_uid + 1

    def fake_stat(value: Path, *args, **kwargs):
        if value == maintenance:
            return DifferentOwner()
        return real_stat(value, *args, **kwargs)

    monkeypatch.setattr(volume_helper.Path, "stat", fake_stat)

    with pytest.raises(ManagedVolumeHelperError, match="maintenance directory"):
        volume_helper.load_helper_request(path)


def test_cli_failure_output_is_bounded_and_does_not_expose_exception(tmp_path, capsys):
    from workspace_runtime_agent.volume_helper import main

    missing = tmp_path / "secret-token-request.json"
    exit_code = main(["--request", str(missing)])
    output = capsys.readouterr()

    assert exit_code == 1
    assert output.err == ""
    assert json.loads(output.out) == {"error": "managed volume helper failed"}
    assert "secret-token-request" not in output.out

    exit_code = main(["--request", str(missing), "secret-extra-argument"])
    output = capsys.readouterr()
    assert exit_code == 1
    assert output.err == ""
    assert json.loads(output.out) == {"error": "managed volume helper failed"}
    assert "secret-extra-argument" not in output.out


def test_agent_image_uses_only_docker_cli_for_named_volume_storage():
    dockerfile = (
        plugin_paths_for(__file__).root
        / "python"
        / "workspace_runtime_agent"
        / "Dockerfile"
    ).read_text(encoding="utf-8")

    assert "docker-cli" in dockerfile
    assert "\n        docker.io \\" not in dockerfile
    for retired_package in ("util-linux", "e2fsprogs", "xfsprogs"):
        assert retired_package not in dockerfile
