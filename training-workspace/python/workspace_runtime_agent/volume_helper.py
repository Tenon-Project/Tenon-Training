from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .managed_volume_contracts import (
    MANAGED_VOLUME_FORMAT_VERSION,
    MANAGED_VOLUME_SCHEMA_VERSION,
    ManagedVolumeContractError,
    ManagedVolumeHelperRequest,
    ManagedVolumeHelperResult,
    ManagedVolumeLayout,
)


_COMMAND_TIMEOUT_SECONDS = 30.0
_MAXIMUM_COMMAND_OUTPUT_BYTES = 64 * 1024
_MAXIMUM_REQUEST_BYTES = 64 * 1024
_LOOP_DEVICE_NAME = re.compile(r"loop([0-9]+)")
_OPEN_DIRECTORY = os.O_DIRECTORY
_OPEN_NOFOLLOW = os.O_NOFOLLOW
_TOOLS = frozenset(
    {
        "/usr/sbin/mkfs.ext4",
        "/usr/sbin/tune2fs",
        "/usr/sbin/losetup",
        "/usr/bin/mount",
        "/usr/bin/umount",
        "/usr/bin/findmnt",
    }
)


class ManagedVolumeHelperError(RuntimeError):
    pass


class ManagedVolumeImageAllocationError(ManagedVolumeHelperError):
    pass


@dataclass(frozen=True, slots=True)
class HelperCommandResult:
    returncode: int
    stdout: str
    stderr: str


class HelperCommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> HelperCommandResult: ...


class ImageAllocator(Protocol):
    def allocate(self, path: Path, size: int) -> None: ...


class SubprocessHelperCommandRunner:
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> HelperCommandResult:
        normalized = tuple(argv)
        if (
            not normalized
            or normalized[0] not in _TOOLS
            or not all(
                isinstance(item, str)
                and item
                and "\x00" not in item
                and "\n" not in item
                and "\r" not in item
                for item in normalized
            )
            or not 0 < timeout <= 120
        ):
            raise ManagedVolumeHelperError("managed volume command is invalid")
        try:
            completed = subprocess.run(
                normalized,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ManagedVolumeHelperError(
                "managed volume command could not complete"
            ) from error
        if (
            len(completed.stdout) > _MAXIMUM_COMMAND_OUTPUT_BYTES
            or len(completed.stderr) > _MAXIMUM_COMMAND_OUTPUT_BYTES
        ):
            raise ManagedVolumeHelperError("managed volume command output is too large")
        try:
            stdout = completed.stdout.decode("utf-8", errors="strict")
            stderr = completed.stderr.decode("utf-8", errors="replace")
        except UnicodeDecodeError as error:
            raise ManagedVolumeHelperError(
                "managed volume command output is invalid"
            ) from error
        return HelperCommandResult(
            returncode=completed.returncode,
            stdout=stdout,
            stderr=stderr,
        )


def _unsupported_fallocate(descriptor: int, offset: int, size: int) -> None:
    del descriptor, offset, size
    raise OSError(errno.EOPNOTSUPP, "posix_fallocate is unavailable")


class PhysicalImageAllocator:
    def __init__(
        self,
        *,
        fallocate: Callable[[int, int, int], None] | None = None,
        random_bytes: Callable[[int], bytes] = secrets.token_bytes,
        block_size: int = 8 * 1024**2,
    ) -> None:
        if (
            isinstance(block_size, bool)
            or not isinstance(block_size, int)
            or not 4096 <= block_size <= 64 * 1024**2
        ):
            raise ValueError("managed volume allocation block size is invalid")
        if fallocate is not None:
            self._fallocate = fallocate
        elif sys.platform == "linux":
            self._fallocate = os.posix_fallocate
        else:
            self._fallocate = _unsupported_fallocate
        if not callable(self._fallocate) or not callable(random_bytes):
            raise TypeError("managed volume allocator dependency is invalid")
        self._random_bytes = random_bytes
        self._block_size = block_size

    def allocate(self, path: Path, size: int) -> None:
        if (
            not path.is_absolute()
            or path.exists()
            or path.is_symlink()
            or isinstance(size, bool)
            or not 16 * 1024**2 <= size <= 10 * 1024**4
        ):
            raise ManagedVolumeHelperError("managed volume image allocation is invalid")
        if not path.parent.is_dir() or path.parent.is_symlink():
            raise ManagedVolumeHelperError("managed volume image root is invalid")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= _OPEN_NOFOLLOW
        descriptor = os.open(path, flags, 0o600)
        try:
            try:
                self._fallocate(descriptor, 0, size)
            except OSError as error:
                if error.errno not in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}:
                    raise
                os.lseek(descriptor, 0, os.SEEK_SET)
                remaining = size
                while remaining:
                    length = min(self._block_size, remaining)
                    block = self._random_bytes(length)
                    if not isinstance(block, bytes) or len(block) != length:
                        raise ManagedVolumeHelperError(
                            "managed volume allocation source is invalid"
                        )
                    view = memoryview(block)
                    while view:
                        written = os.write(descriptor, view)
                        if written <= 0:
                            raise ManagedVolumeHelperError(
                                "managed volume allocation made no progress"
                            )
                        view = view[written:]
                    remaining -= length
            os.fsync(descriptor)
            metadata = os.fstat(descriptor)
            if metadata.st_size != size or metadata.st_blocks * 512 < size:
                raise ManagedVolumeHelperError(
                    "managed volume image is not physically allocated"
                )
        except BaseException:
            os.close(descriptor)
            descriptor = -1
            _remove_owned_regular_file(path)
            raise
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        _fsync_directory(path.parent)


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | _OPEN_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_owned_regular_file(path: Path) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISREG(metadata.st_mode):
        path.unlink()
        _fsync_directory(path.parent)


def _secure_directory(path: Path, *, mode: int = 0o700) -> None:
    if path.is_symlink():
        raise ManagedVolumeHelperError("managed volume directory cannot be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.is_symlink() or not path.is_dir():
        raise ManagedVolumeHelperError("managed volume directory is invalid")
    os.chmod(path, mode, follow_symlinks=False)


def _loop_device_indexes(block_root: Path = Path("/sys/block")) -> tuple[int, ...]:
    try:
        names = tuple(entry.name for entry in block_root.iterdir())
    except OSError as error:
        raise ManagedVolumeHelperError(
            "managed volume loop devices are unavailable"
        ) from error
    indexes: list[int] = []
    for name in names:
        match = _LOOP_DEVICE_NAME.fullmatch(name)
        if match is None:
            continue
        index = int(match.group(1))
        if not 0 <= index <= 4095:
            raise ManagedVolumeHelperError("managed volume loop device is invalid")
        indexes.append(index)
    if not indexes:
        raise ManagedVolumeHelperError("managed volume loop devices are unavailable")
    return tuple(sorted(set(indexes)))


def _ensure_loop_device_nodes(
    *,
    block_root: Path = Path("/sys/block"),
    device_root: Path = Path("/dev"),
    mknod: Callable[[str, int, int], None] = os.mknod,
) -> None:
    # Docker supplies loop-control; nodes are ephemeral in this helper's /dev.
    for index in _loop_device_indexes(block_root):
        path = device_root / f"loop{index}"
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            try:
                mknod(
                    str(path),
                    stat.S_IFBLK | 0o660,
                    os.makedev(7, index),
                )
            except OSError as error:
                raise ManagedVolumeHelperError(
                    "managed volume loop device creation failed"
                ) from error
            continue
        if (
            not stat.S_ISBLK(metadata.st_mode)
            or os.major(metadata.st_rdev) != 7
            or os.minor(metadata.st_rdev) != index
        ):
            raise ManagedVolumeHelperError("managed volume loop device is invalid")


def _require_image(path: Path, expected_size: int) -> None:
    if path.is_symlink() or not path.is_file():
        raise ManagedVolumeHelperError("managed volume image is unavailable")
    metadata = path.stat()
    if metadata.st_size != expected_size or metadata.st_blocks * 512 < expected_size:
        raise ManagedVolumeHelperError("managed volume image allocation is invalid")


def _command(
    commands: HelperCommandRunner,
    argv: Sequence[str],
    *,
    action: str,
) -> HelperCommandResult:
    result = commands.run(tuple(argv), timeout=_COMMAND_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise ManagedVolumeHelperError(f"managed volume {action} failed")
    return result


@dataclass(frozen=True, slots=True)
class _FilesystemMetadata:
    filesystem_uuid: str
    inode_count: int
    byte_count: int


def _filesystem_metadata(
    request: ManagedVolumeHelperRequest,
    commands: HelperCommandRunner,
) -> _FilesystemMetadata:
    result = _command(
        commands,
        ("/usr/sbin/tune2fs", "-l", request.image_path),
        action="metadata verification",
    )
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        normalized_key = key.strip()
        if normalized_key in values:
            raise ManagedVolumeHelperError(
                "managed volume filesystem metadata is invalid"
            )
        values[normalized_key] = value.strip()
    try:
        inode_count = int(values["Inode count"])
        block_count = int(values["Block count"])
        block_size = int(values["Block size"])
        filesystem_uuid = values["Filesystem UUID"]
    except (KeyError, ValueError) as error:
        raise ManagedVolumeHelperError(
            "managed volume filesystem metadata is invalid"
        ) from error
    if (
        filesystem_uuid != request.volume_id
        or inode_count != request.inodes_logical_limit
        or block_count <= 0
        or block_size <= 0
        or block_count * block_size != request.bytes_logical_limit
    ):
        raise ManagedVolumeHelperError("managed volume filesystem identity differs")
    return _FilesystemMetadata(
        filesystem_uuid=filesystem_uuid,
        inode_count=inode_count,
        byte_count=block_count * block_size,
    )


def _validate_loop_device(value: str) -> str:
    try:
        request = ManagedVolumeHelperRequest.from_json(
            {
                "schema_version": MANAGED_VOLUME_SCHEMA_VERSION,
                "action": "detach",
                "maintenance_id": "00000000-0000-0000-0000-000000000001",
                "data_root": "/run/tenon-volume-validation",
                "workspace_id": "00000000-0000-0000-0000-000000000002",
                "volume_id": "00000000-0000-0000-0000-000000000003",
                "image_path": (
                    "/run/tenon-volume-validation/volume-images/"
                    "00000000-0000-0000-0000-000000000003.img"
                ),
                "mount_path": (
                    "/run/tenon-volume-validation/workspaces/"
                    "00000000-0000-0000-0000-000000000002"
                ),
                "bytes_logical_limit": 16 * 1024**2,
                "inodes_logical_limit": 128,
                "uid": 0,
                "gid": 0,
                "loop_device": value,
                "read_only": False,
            }
        )
    except ManagedVolumeContractError as error:
        raise ManagedVolumeHelperError("managed volume loop device is invalid") from error
    return request.loop_device


def _verify_mount(
    request: ManagedVolumeHelperRequest,
    commands: HelperCommandRunner,
    *,
    loop_device: str,
) -> None:
    result = _command(
        commands,
        (
            "/usr/bin/findmnt",
            "--json",
            "--output",
            "SOURCE,FSTYPE,OPTIONS,TARGET",
            "--target",
            request.mount_path,
        ),
        action="mount verify",
    )
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ManagedVolumeHelperError("managed volume mount evidence is invalid") from error
    filesystems = value.get("filesystems") if isinstance(value, dict) else None
    if not isinstance(filesystems, list) or len(filesystems) != 1:
        raise ManagedVolumeHelperError("managed volume mount evidence is invalid")
    entry = filesystems[0]
    options = entry.get("options", "") if isinstance(entry, dict) else ""
    option_set = set(options.split(",")) if isinstance(options, str) else set()
    required_options = {"nosuid", "nodev", "ro" if request.read_only else "rw"}
    if (
        not isinstance(entry, dict)
        or entry.get("source") != loop_device
        or entry.get("fstype") != "ext4"
        or entry.get("target") != request.mount_path
        or not required_options <= option_set
    ):
        raise ManagedVolumeHelperError("managed volume mount identity differs")


def _set_mount_ownership(path: Path, uid: int, gid: int) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | _OPEN_DIRECTORY
        | _OPEN_NOFOLLOW,
    )
    try:
        os.fchown(descriptor, uid, gid)
        os.fchmod(descriptor, 0o700)
        os.fsync(descriptor)
    except OSError as error:
        raise ManagedVolumeHelperError(
            "managed volume ownership assignment failed"
        ) from error
    finally:
        os.close(descriptor)


def _result(
    request: ManagedVolumeHelperRequest,
    *,
    state: str,
    loop_device: str,
) -> ManagedVolumeHelperResult:
    return ManagedVolumeHelperResult.from_json(
        {
            "schema_version": MANAGED_VOLUME_SCHEMA_VERSION,
            "action": request.action,
            "maintenance_id": request.maintenance_id,
            "workspace_id": request.workspace_id,
            "volume_id": request.volume_id,
            "format_version": MANAGED_VOLUME_FORMAT_VERSION,
            "image_path": request.image_path,
            "mount_path": request.mount_path,
            "bytes_logical_limit": request.bytes_logical_limit,
            "inodes_logical_limit": request.inodes_logical_limit,
            "loop_device": loop_device,
            "filesystem_uuid": request.volume_id,
            "state": state,
        }
    )


def execute_helper(
    request: ManagedVolumeHelperRequest,
    *,
    commands: HelperCommandRunner,
    allocator: ImageAllocator,
    syncfs: Callable[[Path], None],
    ownership: Callable[[Path, int, int], None] = _set_mount_ownership,
) -> ManagedVolumeHelperResult:
    if not isinstance(request, ManagedVolumeHelperRequest):
        raise TypeError("request must be ManagedVolumeHelperRequest")
    if not callable(syncfs) or not callable(ownership):
        raise TypeError("syncfs must be callable")
    layout = ManagedVolumeLayout.from_data_root(Path(request.data_root))
    _secure_directory(layout.data_root)
    _secure_directory(layout.image_root)
    _secure_directory(layout.mount_root, mode=0o710)
    image_path = Path(request.image_path)
    mount_path = Path(request.mount_path)

    if request.action == "create":
        if image_path.exists() or image_path.is_symlink():
            raise ManagedVolumeHelperError("managed volume image already exists")
        try:
            try:
                allocator.allocate(image_path, request.bytes_logical_limit)
            except OSError as error:
                raise ManagedVolumeImageAllocationError(
                    "managed volume image allocation failed"
                ) from error
            _require_image(image_path, request.bytes_logical_limit)
            _command(
                commands,
                (
                    "/usr/sbin/mkfs.ext4",
                    "-F",
                    "-q",
                    "-m",
                    "0",
                    "-N",
                    str(request.inodes_logical_limit),
                    "-U",
                    request.volume_id,
                    "-E",
                    "nodiscard,lazy_itable_init=0,lazy_journal_init=0",
                    request.image_path,
                ),
                action="format",
            )
            _require_image(image_path, request.bytes_logical_limit)
            _filesystem_metadata(request, commands)
        except BaseException:
            _remove_owned_regular_file(image_path)
            raise
        return _result(request, state="formatted", loop_device="")

    _require_image(image_path, request.bytes_logical_limit)
    _filesystem_metadata(request, commands)

    if request.action == "inspect":
        association = commands.run(
            (
                "/usr/sbin/losetup",
                "--associated",
                request.image_path,
                "--output",
                "NAME",
                "--noheadings",
            ),
            timeout=_COMMAND_TIMEOUT_SECONDS,
        )
        if association.returncode != 0:
            raise ManagedVolumeHelperError(
                "managed volume loop inspection failed"
            )
        devices = tuple(
            line.strip() for line in association.stdout.splitlines() if line.strip()
        )
        if len(devices) > 1:
            raise ManagedVolumeHelperError(
                "managed volume loop inspection is ambiguous"
            )
        if not devices:
            mount = commands.run(
                (
                    "/usr/bin/findmnt",
                    "--noheadings",
                    "--mountpoint",
                    request.mount_path,
                ),
                timeout=_COMMAND_TIMEOUT_SECONDS,
            )
            if mount.returncode not in {1, 32} or mount.stdout.strip():
                raise ManagedVolumeHelperError(
                    "managed volume mount inspection differs"
                )
            return _result(request, state="detached", loop_device="")
        loop_device = _validate_loop_device(devices[0])
        if request.loop_device and request.loop_device != loop_device:
            raise ManagedVolumeHelperError("managed volume loop identity differs")
        _verify_mount(request, commands, loop_device=loop_device)
        return _result(request, state="mounted", loop_device=loop_device)

    if request.action == "attach":
        if mount_path.is_symlink():
            raise ManagedVolumeHelperError("managed volume mount path is invalid")
        mount_path.mkdir(parents=False, exist_ok=True, mode=0o700)
        if any(mount_path.iterdir()):
            raise ManagedVolumeHelperError("managed volume mount path is not empty")
        if isinstance(commands, SubprocessHelperCommandRunner):
            _ensure_loop_device_nodes()
        loop_result = _command(
            commands,
            (
                "/usr/sbin/losetup",
                "--find",
                "--show",
                "--nooverlap",
                request.image_path,
            ),
            action="loop attach",
        )
        loop_device = _validate_loop_device(loop_result.stdout.strip())
        mounted = False
        try:
            options = "nosuid,nodev,ro" if request.read_only else "nosuid,nodev"
            _command(
                commands,
                (
                    "/usr/bin/mount",
                    "-t",
                    "ext4",
                    "-o",
                    options,
                    loop_device,
                    request.mount_path,
                ),
                action="mount",
            )
            mounted = True
            _verify_mount(request, commands, loop_device=loop_device)
            if not request.read_only:
                ownership(mount_path, request.uid, request.gid)
        except BaseException:
            if mounted:
                commands.run(
                    ("/usr/bin/umount", request.mount_path),
                    timeout=_COMMAND_TIMEOUT_SECONDS,
                )
            commands.run(
                ("/usr/sbin/losetup", "--detach", loop_device),
                timeout=_COMMAND_TIMEOUT_SECONDS,
            )
            raise
        return _result(request, state="mounted", loop_device=loop_device)

    loop_device = _validate_loop_device(request.loop_device)
    _verify_mount(request, commands, loop_device=loop_device)
    if request.action == "verify":
        return _result(request, state="verified", loop_device=loop_device)
    try:
        syncfs(mount_path)
    except BaseException as error:
        raise ManagedVolumeHelperError("managed volume sync failed") from error
    if request.action == "sync":
        return _result(request, state="synced", loop_device=loop_device)
    if isinstance(commands, SubprocessHelperCommandRunner):
        _ensure_loop_device_nodes()
    _command(
        commands,
        ("/usr/bin/umount", request.mount_path),
        action="unmount",
    )
    _command(
        commands,
        ("/usr/sbin/losetup", "--detach", loop_device),
        action="loop detach",
    )
    return _result(request, state="detached", loop_device="")


def _default_syncfs(path: Path) -> None:
    if not path.is_dir() or path.is_symlink():
        raise ManagedVolumeHelperError("managed volume sync path is invalid")
    descriptor = os.open(path, os.O_RDONLY | _OPEN_DIRECTORY)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        operation = libc.syncfs
        operation.argtypes = [ctypes.c_int]
        operation.restype = ctypes.c_int
        if operation(descriptor) != 0:
            error_number = ctypes.get_errno()
            raise OSError(error_number, os.strerror(error_number))
    finally:
        os.close(descriptor)


def load_helper_request(path: Path) -> ManagedVolumeHelperRequest:
    if not path.is_absolute():
        raise ManagedVolumeHelperError("managed volume request file is invalid")
    flags = os.O_RDONLY | _OPEN_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ManagedVolumeHelperError("managed volume request file is invalid") from error
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or not 1 <= metadata.st_size <= _MAXIMUM_REQUEST_BYTES
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise ManagedVolumeHelperError("managed volume request file is invalid")
        chunks: list[bytes] = []
        remaining = metadata.st_size
        while remaining:
            chunk = os.read(descriptor, min(remaining, 16 * 1024))
            if not chunk:
                raise ManagedVolumeHelperError("managed volume request file is truncated")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise ManagedVolumeHelperError("managed volume request file changed")
        value = json.loads(b"".join(chunks).decode("utf-8"))
        request = ManagedVolumeHelperRequest.from_json(value)
    except (UnicodeDecodeError, json.JSONDecodeError, ManagedVolumeContractError) as error:
        raise ManagedVolumeHelperError("managed volume request is invalid") from error
    finally:
        os.close(descriptor)
    layout = ManagedVolumeLayout.from_data_root(Path(request.data_root))
    expected = layout.maintenance_path(request.maintenance_id) / "request.json"
    if path != expected:
        raise ManagedVolumeHelperError("managed volume maintenance request path differs")
    maintenance_metadata = path.parent.stat()
    if (
        path.parent.is_symlink()
        or not path.parent.is_dir()
        or stat.S_IMODE(maintenance_metadata.st_mode) & 0o077
        or maintenance_metadata.st_uid != metadata.st_uid
        or layout.maintenance_root.is_symlink()
    ):
        raise ManagedVolumeHelperError("managed volume maintenance directory is invalid")
    return request


def main(argv: Sequence[str] | None = None) -> int:
    arguments = tuple(sys.argv[1:] if argv is None else argv)
    try:
        if len(arguments) != 2 or arguments[0] != "--request":
            raise ManagedVolumeHelperError("managed volume helper arguments are invalid")
        request = load_helper_request(Path(arguments[1]))
    except (Exception, SystemExit):
        sys.stdout.write('{"error":"managed volume helper failed"}\n')
        return 1
    try:
        result = execute_helper(
            request,
            commands=SubprocessHelperCommandRunner(),
            allocator=PhysicalImageAllocator(),
            syncfs=_default_syncfs,
        )
    except ManagedVolumeHelperError as error:
        sys.stdout.write(
            json.dumps({"error": str(error)}, separators=(",", ":")) + "\n"
        )
        return 1
    except (Exception, SystemExit):
        sys.stdout.write('{"error":"managed volume helper failed"}\n')
        return 1
    encoded = json.dumps(
        result.to_json(),
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(encoded.encode("utf-8")) > _MAXIMUM_COMMAND_OUTPUT_BYTES:
        sys.stdout.write('{"error":"managed volume helper failed"}\n')
        return 1
    sys.stdout.write(encoded + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "HelperCommandResult",
    "ManagedVolumeHelperError",
    "ManagedVolumeImageAllocationError",
    "PhysicalImageAllocator",
    "SubprocessHelperCommandRunner",
    "execute_helper",
    "load_helper_request",
    "main",
]
