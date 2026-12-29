"""受管卷助手模块：在受限子进程内执行 ext4 卷镜像的创建、挂载与卸载。"""

from __future__ import annotations

import ctypes
import json
import os
import re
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
    """受管卷助手操作失败时抛出的异常。"""

    pass


class ManagedVolumeImageAllocationError(ManagedVolumeHelperError):
    """卷镜像分配失败时抛出的异常。"""

    pass


@dataclass(frozen=True, slots=True)
class HelperCommandResult:
    """助手命令执行结果（返回码、标准输出、标准错误）。"""

    returncode: int  # 进程返回码。
    stdout: str  # 标准输出。
    stderr: str  # 标准错误。


class HelperCommandRunner(Protocol):
    """助手命令运行器协议。"""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> HelperCommandResult:
        """执行命令并返回结果。"""
        ...


class ImageAllocator(Protocol):
    """卷镜像分配器协议。"""

    def allocate(self, path: Path, size: int) -> None:
        """在指定路径分配指定大小的镜像文件。"""
        ...


class SubprocessHelperCommandRunner:
    """基于 subprocess 的命令运行器：白名单工具、超时与输出限制。"""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> HelperCommandResult:
        """执行白名单内的卷管理命令并返回结果。"""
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


class SparseImageAllocator:
    """稀疏镜像分配器：创建指定大小的稀疏文件并验证。"""

    def allocate(self, path: Path, size: int) -> None:
        """创建稀疏卷镜像文件（O_EXCL + ftruncate + fsync）。"""
        if (
            not path.is_absolute()
            or path.exists()
            or path.is_symlink()
            or type(size) is not int
            or not 16 * 1024**2 <= size <= 10 * 1024**4
        ):
            raise ManagedVolumeHelperError("managed volume image allocation is invalid")
        if not path.parent.is_dir() or path.parent.is_symlink():
            raise ManagedVolumeHelperError("managed volume image root is invalid")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_NOFOLLOW
        descriptor = os.open(path, flags, 0o600)
        try:
            os.ftruncate(descriptor, size)
            os.fsync(descriptor)
            metadata = os.fstat(descriptor)
            if metadata.st_size != size or metadata.st_blocks * 512 >= size:
                raise ManagedVolumeHelperError("managed volume sparse allocation failed")
        except BaseException:
            _remove_owned_regular_file(path)
            raise
        finally:
            os.close(descriptor)
        _fsync_directory(path.parent)


def _fsync_directory(path: Path) -> None:
    """对目录执行 fsync 确保持久化。"""
    flags = os.O_RDONLY | _OPEN_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_owned_regular_file(path: Path) -> None:
    """删除属于本进程的普通文件（仅常规文件，不跟随符号链接）。"""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISREG(metadata.st_mode):
        path.unlink()
        _fsync_directory(path.parent)


def _secure_directory(path: Path, *, mode: int = 0o700) -> None:
    """确保安全目录存在（拒绝符号链接，设置权限）。"""
    if path.is_symlink():
        raise ManagedVolumeHelperError("managed volume directory cannot be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.is_symlink() or not path.is_dir():
        raise ManagedVolumeHelperError("managed volume directory is invalid")
    os.chmod(path, mode, follow_symlinks=False)


def _loop_device_indexes(block_root: Path = Path("/sys/block")) -> tuple[int, ...]:
    """枚举 /sys/block 下的 loop 设备索引。"""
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
    """确保 /dev 下的 loop 设备节点存在（缺失时通过 mknod 创建）。"""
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
    """校验卷镜像文件存在、大小正确且无硬链接。"""
    if path.is_symlink() or not path.is_file():
        raise ManagedVolumeHelperError("managed volume image is unavailable")
    metadata = path.stat()
    if metadata.st_size != expected_size or metadata.st_nlink != 1:
        raise ManagedVolumeHelperError("managed volume image allocation is invalid")


def _command(
    commands: HelperCommandRunner,
    argv: Sequence[str],
    *,
    action: str,
) -> HelperCommandResult:
    """执行命令并在返回码非零时抛出助手异常。"""
    result = commands.run(tuple(argv), timeout=_COMMAND_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise ManagedVolumeHelperError(f"managed volume {action} failed")
    return result


@dataclass(frozen=True, slots=True)
class _FilesystemMetadata:
    """文件系统元数据（UUID、inode 数、字节数）。"""

    filesystem_uuid: str  # 文件系统 UUID。
    inode_count: int  # inode 总数。
    byte_count: int  # 总字节数。


def _format_inode_count(request: ManagedVolumeHelperRequest) -> int:
    """按卷几何计算格式化时的 inode 数量（大卷按组对齐）。"""
    group_bytes = 4096 * 32768
    if request.bytes_logical_limit < 1024**3:
        return request.inodes_logical_limit
    groups = (request.bytes_logical_limit + group_bytes - 1) // group_bytes
    alignment = groups * (4096 // 256)
    count = request.inodes_logical_limit // alignment * alignment
    if count == 0:
        raise ManagedVolumeHelperError("inode limit is too small for the volume geometry")
    return count


def _filesystem_metadata(
    request: ManagedVolumeHelperRequest,
    commands: HelperCommandRunner,
) -> _FilesystemMetadata:
    """通过 tune2fs 读取并校验卷镜像的文件系统元数据。"""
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
        or (inode_count != request.inodes_logical_limit and inode_count != _format_inode_count(request))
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
    """通过契约解析器校验 loop 设备名称合法性。"""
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
    """通过 findmnt 校验挂载身份（源设备、fstype、目标路径与选项）。"""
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
    """设置挂载点属主与权限（不跟随符号链接）。"""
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
    """由请求与状态构造助手结果对象。"""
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
    """执行受管卷助手请求：按 action 分派 create/inspect/attach/verify/sync/detach。"""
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
                    *(("-b", "4096", "-I", "256", "-g", "32768") if request.bytes_logical_limit >= 1024**3 else ()),
                    "-N",
                    str(_format_inode_count(request)),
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
            options = "nosuid,nodev,ro" if request.read_only else "nosuid,nodev,discard"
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
    """通过 libc syncfs 系统调用同步文件系统。"""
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
    """安全加载助手请求文件：校验路径、权限、大小与维护目录身份。"""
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
    """助手进程入口：解析请求、执行操作并输出 JSON 结果。"""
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
            allocator=SparseImageAllocator(),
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
    "SparseImageAllocator",
    "SubprocessHelperCommandRunner",
    "execute_helper",
    "load_helper_request",
    "main",
]
