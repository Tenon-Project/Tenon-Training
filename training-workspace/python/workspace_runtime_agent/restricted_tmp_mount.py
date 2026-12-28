"""宿主所有的配额化 /tmp 别名挂载；不接受用户传入的挂载路径。

先分离（detached）再受限挂载 Linux bind 克隆：源与目标都固定为目录描述符。
普通 Docker bind 会静默丢失请求的 noexec/nosuid/nodev 选项。
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import platform
import re
import stat
import sys
from dataclasses import dataclass

from .managed_volume_backend import ManagedVolumeBackendError, _atomic_json
from .managed_volume_contracts import ManagedVolumeLayout, ManagedVolumeRecord

TMP_ROOT = "/home/.tenon-tools/tmp"
TMP_FLAGS = frozenset({"rw", "nosuid", "nodev", "noexec"})
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ESCAPE = re.compile(r"\\([0-7]{3})")


class TmpMountUnsupported(ManagedVolumeBackendError):
    """内核未实现受限分离挂载原语时抛出。"""


def _unescape(text: str) -> str:
    """还原 mountinfo 中的八进制转义序列。"""
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), text)


@dataclass(frozen=True, slots=True)
class MountEntry:
    """mountinfo 单行挂载条目：挂载 ID、根路径、目标、选项与文件系统来源。"""

    mount_id: int
    root: str
    target: str
    options: frozenset[str]
    filesystem: str
    source: str

    @classmethod
    def parse(cls, line: str) -> MountEntry:
        """解析 mountinfo 单行；字段缺失或非法时抛 ManagedVolumeBackendError。"""
        fields = line.split()
        try:
            separator = fields.index("-")
            return cls(
                int(fields[0]), _unescape(fields[3]), _unescape(fields[4]),
                frozenset(fields[5].split(",")), fields[separator + 1],
                _unescape(fields[separator + 2]),
            )
        except (ValueError, IndexError) as error:
            raise ManagedVolumeBackendError("workspace tmp mountinfo is invalid") from error


def read_mount(path: Path) -> MountEntry | None:
    """在 /proc/self/mountinfo 中查找目标的唯一挂载条目；堆叠挂载报错。"""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ManagedVolumeBackendError("workspace tmp mountinfo unavailable") from error
    entries = [entry for line in lines if (entry := MountEntry.parse(line)).target == str(path)]
    if len(entries) > 1:
        raise ManagedVolumeBackendError("workspace tmp mount is stacked")
    return entries[0] if entries else None


def fd_mount_id(fd: int) -> int:
    """从 fdinfo 读取描述符所属挂载的 mnt_id；缺失或非法时报错。"""
    try:
        lines = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="utf-8")
        values = re.findall(r"^mnt_id:\s*([0-9]+)\s*$", lines, re.MULTILINE)
    except OSError as error:
        raise ManagedVolumeBackendError("workspace tmp descriptor mount identity unavailable") from error
    if len(values) != 1 or int(values[0]) < 1:
        raise ManagedVolumeBackendError("workspace tmp descriptor mount identity invalid")
    return int(values[0])


class LinuxRestrictedMountOps:
    """使用 Linux 5.12+ 分离挂载原语；不提供更弱的 bind 或特权容器替代。"""

    class _Attr(ctypes.Structure):
        """move_mount 的属性载荷：挂载到新命名空间并标记 detached。"""

        _fields_ = [
            ("attr_set", ctypes.c_uint64), ("attr_clr", ctypes.c_uint64),
            ("propagation", ctypes.c_uint64), ("userns_fd", ctypes.c_uint64),
        ]

    @staticmethod
    def _call(libc, number: int, *args) -> int:
        """执行一次裸系统调用；内核不支持时抛 TmpMountUnsupported，其余失败抛后端错误。"""
        result = libc.syscall(number, *args)
        if result < 0:
            error = ctypes.get_errno()
            if error in {errno.ENOSYS, errno.EOPNOTSUPP}:
                raise TmpMountUnsupported("kernel does not support restricted workspace tmp mounts")
            raise ManagedVolumeBackendError(f"restricted workspace tmp mount failed (errno={error})")
        return int(result)

    def attach(self, source_fd: int, target_fd: int) -> None:
        """把源目录克隆为 detached 受限挂载并移动到目标描述符（open_tree→move_mount）。"""
        # These syscall numbers are stable for the supported Linux architectures.
        if sys.platform != "linux" or platform.machine() not in {
            "x86_64", "aarch64", "loongarch64",
        }:
            raise TmpMountUnsupported("kernel architecture does not support restricted workspace tmp mounts")
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        # open_tree(..., OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC | AT_EMPTY_PATH)
        tree = self._call(libc, 428, source_fd, b"", 0x1 | os.O_CLOEXEC | 0x1000)
        try:
            # mounthood is still detached: never expose an unrestricted alias.
            attrs = self._Attr(0x2 | 0x4 | 0x8, 0, 0, 0)
            self._call(libc, 442, tree, b"", 0x1000, ctypes.byref(attrs), ctypes.sizeof(attrs))
            # MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH, no pathname lookup.
            self._call(libc, 429, tree, b"", target_fd, b"", 0x4 | 0x40)
        finally:
            os.close(tree)

    def detach(self, target: Path) -> None:
        """卸载目标路径；禁止懒卸载或强制卸载活跃挂载。"""
        libc = ctypes.CDLL(None, use_errno=True)
        libc.umount2.argtypes = (ctypes.c_char_p, ctypes.c_int)
        libc.umount2.restype = ctypes.c_int
        # Never lazy-unmount or force an active mount.
        if libc.umount2(os.fsencode(target), 0) != 0:
            raise ManagedVolumeBackendError(
                f"restricted workspace tmp unmount failed (errno={ctypes.get_errno()})"
            )


def _private_directory(parent_fd: int, name: str, uid: int, gid: int, *, create: bool) -> int:
    """在父目录描述符下打开（可选创建）私有目录并校验属主与 0700 权限。

    只对自己新建的目录做 chmod/chown，绝不改动已存在的路径、符号链接或
    攻击者可写的条目；失败时关闭描述符并抛出。
    """
    created = False
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            pass
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        if created:
            # Never change pre-existing user paths, symlinks or attacker-owned entries.
            os.fchmod(fd, 0o700)
            os.fchown(fd, uid, gid)
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, 0o700):
            raise ManagedVolumeBackendError("workspace tmp directory ownership or mode differs")
        return fd
    except BaseException:
        os.close(fd)
        raise


class RestrictedWorkspaceTmp:
    """只挂载 root 的控制别名；真实字节始终留在 HOME。"""

    def __init__(self, layout: ManagedVolumeLayout, *, ops=None, mount_reader=read_mount,
                 descriptor_mount_id=fd_mount_id) -> None:
        """绑定卷布局、挂载操作与原语（挂载读取/描述符挂载 ID 可注入测试替身）。"""
        self.layout = layout
        self.ops = ops or LinuxRestrictedMountOps()
        self.read_mount = mount_reader
        self.fd_mount_id = descriptor_mount_id

    def target(self, record: ManagedVolumeRecord) -> Path:
        """返回工作区在控制根下的别名挂载目标路径。"""
        return self.layout.control_root / "runtime-tmp" / record.workspace_id

    @staticmethod
    def matches(entry: MountEntry, dataset: str, target: Path, *, root: str = TMP_ROOT) -> bool:
        """判断挂载条目是否为该数据集在目标路径上的合格受限别名（文件系统/选项/根路径全匹配）。"""
        return (
            entry.filesystem == "zfs" and entry.source == dataset
            and entry.root == root and entry.target == str(target)
            and TMP_FLAGS <= entry.options and "ro" not in entry.options
        )

    def _receipt_path(self, record: ManagedVolumeRecord) -> Path:
        """返回挂载回执 JSON 文件路径（目标路径换 .json 后缀）。"""
        return self.target(record).with_suffix(".json")

    def _receipt(self, record: ManagedVolumeRecord, dataset: str) -> dict | None:
        """安全读取挂载回执：O_NOFOLLOW、0600、≤4096 字节并校验字段集合与身份。"""
        path = self._receipt_path(record)
        if not path.exists() and not path.is_symlink():
            return None
        control = self._control_fd(create=False)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=control)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096
                ):
                    raise ManagedVolumeBackendError("workspace tmp receipt is unsafe")
                data = json.loads(os.read(fd, 4097))
            finally:
                os.close(fd)
        except (OSError, ValueError) as error:
            raise ManagedVolumeBackendError("workspace tmp receipt is invalid") from error
        finally:
            os.close(control)
        if (
            not isinstance(data, dict)
            or set(data) != {"schema", "workspace_id", "volume_id", "dataset", "writer_epoch",
                             "mount_id", "device", "inode"}
            or data["schema"] != 1 or data["workspace_id"] != record.workspace_id
            or data["volume_id"] != record.volume_id or data["dataset"] != dataset
            or any(type(data[key]) is not int or data[key] < 1
                   for key in ("writer_epoch", "mount_id", "device", "inode"))
            or (record.writer_epoch > 0 and data["writer_epoch"] != record.writer_epoch)
        ):
            raise ManagedVolumeBackendError("workspace tmp receipt identity differs")
        return data

    def _record_mount(self, source: int, record: ManagedVolumeRecord, dataset: str, entry: MountEntry) -> None:
        """写入挂载回执；已有回执且内容不同则视为被篡改并报错。"""
        info = os.fstat(source)
        value = {"schema": 1, "workspace_id": record.workspace_id, "volume_id": record.volume_id,
                 "dataset": dataset, "writer_epoch": record.writer_epoch, "mount_id": entry.mount_id,
                 "device": info.st_dev, "inode": info.st_ino}
        prior = self._receipt(record, dataset)
        if prior is not None and prior != value:
            raise ManagedVolumeBackendError("workspace tmp existing receipt changed")
        if prior is None:
            _atomic_json(self._receipt_path(record), value, mode=0o600)

    def _verify_receipt(self, record: ManagedVolumeRecord, dataset: str, entry: MountEntry,
                        receipt: dict) -> None:
        """用固定 inode 与内核挂载 ID 复核别名（用户改名 HOME 子树不影响证明）。"""
        target = self.target(record)
        # The user may legitimately rename their HOME subtree after launch.
        # The pinned inode and kernel mount ID, not a user pathname, prove the
        # exact alias for cleanup; the container can never edit the receipt.
        if (
            entry.mount_id != receipt["mount_id"]
            or not self.matches(entry, dataset, target, root=entry.root)
        ):
            raise ManagedVolumeBackendError("workspace tmp pinned mount receipt differs")
        fd = os.open(target, _DIR_FLAGS)
        try:
            info = os.fstat(fd)
            if (
                self.fd_mount_id(fd) != entry.mount_id
                or (info.st_dev, info.st_ino) != (receipt["device"], receipt["inode"])
            ):
                raise ManagedVolumeBackendError("workspace tmp pinned source inode differs")
        finally:
            os.close(fd)

    def source_fd(self, record: ManagedVolumeRecord, dataset_path: Path, *, create: bool) -> int:
        """沿数据集 → home → .tenon-tools → tmp 逐级打开目录描述符，校验属主与挂载边界一致。"""
        descriptors = []
        try:
            parent = os.open(dataset_path, _DIR_FLAGS)
            descriptors.append(parent)
            identity = self.fd_mount_id(parent)
            home = os.open("home", _DIR_FLAGS, dir_fd=parent)
            descriptors.append(home)
            info = os.fstat(home)
            if (info.st_uid, info.st_gid) != (record.uid, record.gid):
                raise ManagedVolumeBackendError("workspace tmp HOME ownership differs")
            if self.fd_mount_id(home) != identity:
                raise ManagedVolumeBackendError("workspace tmp HOME crosses a mount boundary")
            for name in (".tenon-tools", "tmp"):
                home = _private_directory(home, name, record.uid, record.gid, create=create)
                descriptors.append(home)
                if self.fd_mount_id(home) != identity:
                    raise ManagedVolumeBackendError("workspace tmp source crosses a mount boundary")
            return descriptors.pop()
        except OSError as error:
            raise ManagedVolumeBackendError("workspace tmp source is not a safe directory") from error
        finally:
            for fd in reversed(descriptors):
                os.close(fd)

    def _control_fd(self, *, create: bool) -> int:
        """打开 root 控制根下的 runtime-tmp 私有目录；拒绝符号链接父级与异常属主/权限。"""
        # Agent provisions this trusted control root. Refuse symlink parents
        # and unexpected ownership/modes rather than permitting arbitrary paths.
        path = self.layout.control_root
        if path.resolve(strict=False) != path:
            raise ManagedVolumeBackendError("workspace tmp control path is unsafe")
        fd = os.open(path, _DIR_FLAGS)
        try:
            info = os.fstat(fd)
            uid, gid = os.geteuid(), os.getegid()
            if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise ManagedVolumeBackendError("workspace tmp control root is not private")
            return _private_directory(fd, "runtime-tmp", uid, gid, create=create)
        finally:
            os.close(fd)

    def _verify(self, source: int, record: ManagedVolumeRecord, dataset: str) -> MountEntry:
        """校验目标别名挂载的条目、源 inode 与挂载 ID 三者一致。"""
        target = self.target(record)
        entry = self.read_mount(target)
        if entry is None or not self.matches(entry, dataset, target):
            raise ManagedVolumeBackendError("workspace tmp alias mount identity or restrictions differ")
        fd = os.open(target, _DIR_FLAGS)
        try:
            info, expected = os.fstat(fd), os.fstat(source)
            if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
                raise ManagedVolumeBackendError("workspace tmp alias source inode differs")
            if self.fd_mount_id(fd) != entry.mount_id:
                raise ManagedVolumeBackendError("workspace tmp alias mount replaced")
        finally:
            os.close(fd)
        return entry

    def prepare(self, record: ManagedVolumeRecord, dataset: str, dataset_path: Path) -> Path:
        """准备工作区别名：校验卷围栏后克隆挂载、复核并写回执；失败路径隔离可疑挂载。"""
        if record.state != "ready" or record.writer_epoch < 1 or record.read_only:
            raise ManagedVolumeBackendError("workspace tmp requires a fenced writable volume")
        source = self.source_fd(record, dataset_path, create=True)
        control = target_fd = None
        created_mount = False
        try:
            control = self._control_fd(create=True)
            target = self.target(record)
            entry = self.read_mount(target)
            if entry is None:
                target_fd = _private_directory(control, record.workspace_id, os.geteuid(), os.getegid(), create=True)
                if os.listdir(target_fd):
                    raise ManagedVolumeBackendError("workspace tmp control mountpoint is not empty")
                self.ops.attach(source, target_fd)
                created_mount = True
            entry = self._verify(source, record, dataset)
            self._record_mount(source, record, dataset, entry)
            return target
        except TmpMountUnsupported:
            # No live (possibly weaker) alias is attached on unsupported kernel.
            if control is not None and self.read_mount(self.target(record)) is None:
                try:
                    os.rmdir(record.workspace_id, dir_fd=control)
                except FileNotFoundError:
                    pass
            raise
        except BaseException:
            # If verification of a freshly attached clone failed, never force
            # or touch a different mount. Leave a suspicious alias quarantined.
            if created_mount:
                entry = self.read_mount(self.target(record))
                if entry is not None and self.matches(entry, dataset, self.target(record)):
                    self.ops.detach(self.target(record))
            raise
        finally:
            if target_fd is not None:
                os.close(target_fd)
            if control is not None:
                os.close(control)
            os.close(source)

    def existing(self, record: ManagedVolumeRecord, dataset: str, dataset_path: Path) -> MountEntry | None:
        """读取已存在的别名：有回执则复核，无回执则回源验证；空挂点与回执一并清理。"""
        target = self.target(record)
        receipt = self._receipt(record, dataset)
        if not target.exists() and not target.is_symlink() and receipt is None:
            return None
        control = self._control_fd(create=False)
        try:
            entry = self.read_mount(target)
            if entry is None:
                # Only remove a private, empty host mountpoint; never recurse.
                try:
                    fd = _private_directory(control, record.workspace_id, os.geteuid(), os.getegid(), create=False)
                except FileNotFoundError:
                    pass
                else:
                    try:
                        if os.listdir(fd):
                            raise ManagedVolumeBackendError("workspace tmp detached mountpoint is not empty")
                    finally:
                        os.close(fd)
                    os.rmdir(record.workspace_id, dir_fd=control)
                if receipt is not None:
                    os.unlink(self._receipt_path(record).name, dir_fd=control)
                    os.fsync(control)
                return None
            if receipt is not None:
                self._verify_receipt(record, dataset, entry, receipt)
                return entry
            # Interrupted prepare prior to receipt publication and before any
            # Docker launch: the alias must still prove its original source.
            source = self.source_fd(record, dataset_path, create=False)
            try:
                return self._verify(source, record, dataset)
            finally:
                os.close(source)
        finally:
            os.close(control)

    def detach(self, record: ManagedVolumeRecord, dataset: str, dataset_path: Path) -> None:
        """卸载工作区别名并确认已脱离挂载，随后清理挂点与回执。"""
        entry = self.existing(record, dataset, dataset_path)
        if entry is None:
            return
        target = self.target(record)
        self.ops.detach(target)
        if self.read_mount(target) is not None:
            raise ManagedVolumeBackendError("workspace tmp alias remains mounted")
        self.existing(record, dataset, dataset_path)


def verify_agent_alias(dataset_path: Path, alias: Path) -> None:
    """校验受限内核挂载已从宿主安全传播到 Agent：源/别名挂载、inode 与挂载边界全一致。"""
    root = read_mount(dataset_path)
    mount = read_mount(alias)
    if (
        root is None or root.root != "/" or root.filesystem != "zfs"
        or mount is None or not RestrictedWorkspaceTmp.matches(mount, root.source, alias)
    ):
        raise ManagedVolumeBackendError("workspace tmp alias was not safely propagated")
    descriptors = []
    try:
        source = os.open(dataset_path, _DIR_FLAGS)
        descriptors.append(source)
        if fd_mount_id(source) != root.mount_id:
            raise ManagedVolumeBackendError("workspace tmp dataset mount was replaced")
        for name in ("home", ".tenon-tools", "tmp"):
            source = os.open(name, _DIR_FLAGS, dir_fd=source)
            descriptors.append(source)
            if fd_mount_id(source) != root.mount_id:
                raise ManagedVolumeBackendError("workspace tmp source crosses a mount boundary")
        target = os.open(alias, _DIR_FLAGS)
        descriptors.append(target)
        info, expected = os.fstat(target), os.fstat(source)
        if (
            (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)
            or fd_mount_id(target) != mount.mount_id
        ):
            raise ManagedVolumeBackendError("workspace tmp propagated alias inode differs")
    except OSError as error:
        raise ManagedVolumeBackendError("workspace tmp propagated paths are unsafe") from error
    finally:
        for fd in reversed(descriptors):
            os.close(fd)
