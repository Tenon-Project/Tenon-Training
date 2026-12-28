"""由范围严格受限的可信宿主服务管理的原生 ZFS 数据集。

只有宿主服务调用 ZFS。Agent 只拿到本地 root-only Unix socket；
用户容器永远不会拿到该 socket、ZFS CLI 或 /dev/zfs。
"""
from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import re
import socket
import socketserver
import signal
import stat
import struct
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from .managed_volume_contracts import ManagedVolumeGeometry, ManagedVolumeLayout, ManagedVolumeRecord
from .managed_volume_backend import (
    ManagedVolumeAttachment, ManagedVolumeBackendError, ManagedVolumeUsage,
    PortableManagedVolumeBackend, _atomic_json, _fsync_directory, _measure_live_loop_tree,
    _remove_owned_mount_directory, _secure_directory,
)
from .restricted_tmp_mount import (
    MountEntry, RestrictedWorkspaceTmp, TmpMountUnsupported,
)

_ROOT = "org.tenon:workspace-root"
_OWNER = "org.tenon:workspace-id"
_VOLUME = "org.tenon:volume-id"
_INITIALIZED = "org.tenon:initialized"
_PROPS = (
    "type", "mountpoint", "canmount", "mounted", "readonly", "refquota", "refreservation",
    "referenced", "logicalreferenced", "compression", "dedup", "copies", "setuid",
    "devices", "atime", "sharenfs", "sharesmb", "snapdir", _OWNER, _VOLUME, _INITIALIZED,
)
_FIXED = {
    "canmount": "noauto", "readonly": "off", "compression": "off", "dedup": "off",
    "copies": "1", "setuid": "off", "devices": "off", "atime": "off",
    "sharenfs": "off", "sharesmb": "off", "snapdir": "hidden",
}
_DATASET = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.:-]*)+\Z")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_RPC_MAX = 64 * 1024
_MAX_PINNED_MOUNT_SCOPES = 128
_logger = logging.getLogger(__name__)


def _uuid(value: object) -> str:
    """校验规范小写 UUID 字符串。"""

    if not isinstance(value, str) or not _UUID.fullmatch(value) or str(UUID(value)) != value:
        raise ManagedVolumeBackendError("ZFS dataset identity is invalid")
    return value


def _number(value: str) -> int:
    """解析 ZFS 数值属性。"""

    if not value.isascii() or not value.isdecimal() or len(value) > 20:
        raise ManagedVolumeBackendError("ZFS numeric property is invalid")
    return int(value)


def _run(executable: str, args: tuple[str, ...]):
    """以净化环境运行外部命令。"""

    return subprocess.run(
        (executable, *args), check=False, text=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )


@dataclass(frozen=True, slots=True)
class _MountScope:
    """挂载命名空间/根目录句柄：固定 key 并持有 pinned fd。"""

    # Mount namespaces alone are insufficient: mountinfo is relative to the
    # task's root. Bind-mounted aliases can have the same inode but different
    # mount IDs. Keep both handles pinned throughout this single scan so Linux
    # cannot reuse their identities after task exit.
    key: tuple[int, int, int, int, int]
    namespace_fd: int
    root_fd: int

    def close(self) -> None:
        """关闭 pinned 句柄。"""

        os.close(self.root_fd)
        os.close(self.namespace_fd)


def _open_mount_scope(process: Path) -> _MountScope | None:
    """返回稳定的命名空间/根 key，否则回退到原 per-PID 路径。

    Linux O_PATH 是必要的：检查 root 时不打开、不遍历用户文件。
    scope 可能消失或不可观测（如内核线程或僵尸进程）；
    任何一种失败都不允许跳过 mountinfo。
    """
    if not hasattr(os, "O_PATH"):
        return None
    ns_fd = root_fd = None
    try:
        ns_fd = os.open(process / "ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
        root_fd = os.open(process / "root", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        namespace, root = os.fstat(ns_fd), os.fstat(root_fd)
        fdinfo = Path(f"/proc/self/fdinfo/{root_fd}").read_text(encoding="utf-8")
        mounts = re.findall(r"^mnt_id:\s*([0-9]+)\s*$", fdinfo, re.MULTILINE)
        if len(mounts) != 1 or int(mounts[0]) < 1:
            return None
        result = _MountScope((namespace.st_dev, namespace.st_ino, root.st_dev,
                              root.st_ino, int(mounts[0])), ns_fd, root_fd)
        ns_fd = root_fd = None  # result owns the pinned descriptors
        return result
    except (OSError, ValueError, UnicodeError):
        return None
    finally:
        if root_fd is not None:
            os.close(root_fd)
        if ns_fd is not None:
            os.close(ns_fd)


def _scope_matches(process: Path, expected: tuple[int, int, int, int, int]) -> bool:
    """判断进程挂载 scope 是否与期望 key 一致。"""

    scope = _open_mount_scope(process)
    if scope is None:
        return False
    try:
        return scope.key == expected
    finally:
        scope.close()


class ZfsDatasetManager:
    """在专用父数据集下以固定子名与本地所有权属性管理 ZFS 数据集。"""

    def __init__(self, parent: str, data_root: Path, runner=None, *, runtime_tmp=None):
        """校验父数据集与数据根并装配布局。"""

        if not isinstance(parent, str) or not _DATASET.fullmatch(parent) or len(parent) > 180:
            raise ManagedVolumeBackendError("dedicated ZFS dataset parent is invalid")
        self.parent = parent
        self.layout = ManagedVolumeLayout.from_data_root(data_root)
        if any(ch.isspace() or ch in ",@" for ch in str(data_root)):
            raise ManagedVolumeBackendError("ZFS data root is invalid")
        self.runner = runner or _run
        self.runtime_tmp = runtime_tmp or RestrictedWorkspaceTmp(self.layout)

    def _zfs(self, *args: str, allow_error: bool = False):
        """运行 zfs 命令并限制响应大小。"""

        result = self.runner("/usr/sbin/zfs", tuple(args))
        if len(result.stdout) > 2**20 or len(result.stderr) > 2**20:
            raise ManagedVolumeBackendError("ZFS command response is too large")
        if result.returncode and not allow_error:
            raise ManagedVolumeBackendError("ZFS dataset operation failed")
        return result

    def _get(self, dataset: str, props: tuple[str, ...]):
        """读取数据集属性并校验完整性。"""

        result = self._zfs("get", "-Hp", "-o", "property,value,source", ",".join(props), dataset)
        values = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 3 or fields[0] not in props or fields[0] in values:
                raise ManagedVolumeBackendError("ZFS property response differs")
            values[fields[0]] = (fields[1], fields[2])
        if set(values) != set(props):
            raise ManagedVolumeBackendError("ZFS property response is incomplete")
        return values

    def _parent(self):
        """校验专用父数据集所有权。"""

        p = self._get(self.parent, ("type", "canmount", "mountpoint", "mounted", _ROOT))
        if (p["type"][0] != "filesystem" or p["canmount"][0] != "off" or
            p["mountpoint"][0] != "none" or p["mounted"][0] != "no" or p[_ROOT] != ("1", "local")):
            raise ManagedVolumeBackendError("ZFS dedicated parent ownership differs")

    def _identity(self, record: ManagedVolumeRecord) -> tuple[str, Path]:
        """推导数据集身份与挂载路径并校验路径安全。"""

        if record.storage_backend != "zfs_dataset" or record.loop_device:
            raise ManagedVolumeBackendError("ZFS volume record backend differs")
        wid, vid = _uuid(record.workspace_id), _uuid(record.volume_id)
        path = self.layout.mount_path(wid)
        # All ancestors are deployment-selected and must not traverse symlinks.
        for candidate in (self.layout.data_root, self.layout.mount_root, path):
            if candidate.is_symlink() or candidate.resolve(strict=False) != candidate:
                raise ManagedVolumeBackendError("ZFS mount path is unsafe")
        return f"{self.parent}/ws-{vid}", path

    def _mountpoint_property(self, path: Path) -> str:
        """按池 altroot 计算挂载点属性值。"""

        result = self.runner("/usr/sbin/zpool", ("get", "-Hp", "-o", "value", "altroot", self.parent.split("/", 1)[0]))
        if result.returncode or len(result.stdout.splitlines()) != 1:
            raise ManagedVolumeBackendError("ZFS pool altroot cannot be verified")
        value = result.stdout.strip()
        if value in {"-", "/"}:
            return str(path)
        altroot = Path(value)
        if not altroot.is_absolute() or altroot.resolve(strict=False) != altroot:
            raise ManagedVolumeBackendError("ZFS pool altroot is invalid")
        try:
            relative = path.relative_to(altroot)
        except ValueError as error:
            raise ManagedVolumeBackendError("ZFS mount path is outside pool altroot") from error
        if not relative.parts:
            raise ManagedVolumeBackendError("ZFS mount path equals pool altroot")
        return "/" + relative.as_posix()

    def exists(self, record: ManagedVolumeRecord) -> bool:
        """检查数据集是否存在（顺带清理残留挂载）。"""

        self._parent()
        dataset, path = self._identity(record)
        listed = self._zfs("list", "-H", "-r", "-d", "1", "-t", "filesystem,volume", "-o", "name", self.parent)
        names = listed.stdout.splitlines()
        if self.parent not in names or len(names) != len(set(names)):
            raise ManagedVolumeBackendError("ZFS parent dataset inventory differs")
        if dataset not in names:
            self._mount(dataset, path, expected=False)
            return False
        self._properties(record)
        return True

    def _properties(self, record: ManagedVolumeRecord, *, geometry=True):
        """读取并校验数据集全部属性与配额。"""

        self._parent()
        dataset, path = self._identity(record)
        p = self._get(dataset, _PROPS)
        if p["mountpoint"] != (str(path), "local"):
            raise ManagedVolumeBackendError("ZFS mountpoint property differs")
        for key, expected in {**_FIXED, _OWNER: record.workspace_id, _VOLUME: record.volume_id,
                              }.items():
            if key == "readonly" and p["mounted"][0] == "yes" and p[key] == ("on", "temporary"):
                # zfs mount -o ro exposes the read-only mount override as temporary,
                # not a mutation of the verified local readonly=off setting.
                continue
            if p[key] != (expected, "local"):
                raise ManagedVolumeBackendError("ZFS dataset ownership or properties differ")
        if p[_INITIALIZED] not in {("0", "local"), ("1", "local")}:
            raise ManagedVolumeBackendError("ZFS initialization identity differs")
        if p["type"][0] != "filesystem" or p["mounted"][0] not in {"yes", "no"}:
            raise ManagedVolumeBackendError("ZFS dataset type differs")
        quota = _number(p["refquota"][0])
        raw_reserve, source = p["refreservation"]
        reserve = 0 if raw_reserve == "none" else _number(raw_reserve)
        if p["refquota"][1] != "local" or not (
            source == "local" or (not reserve and source == "default")
        ):
            raise ManagedVolumeBackendError("ZFS quotas are not local")
        if geometry and (quota != record.bytes_logical_limit or reserve not in {0, quota}):
            raise ManagedVolumeBackendError("ZFS dataset quota differs")
        return dataset, path, {
            "mounted": p["mounted"][0] == "yes", "initialized": p[_INITIALIZED][0] == "1", "refquota": quota, "refreservation": reserve,
            "referenced": _number(p["referenced"][0]),
            "logicalreferenced": _number(p["logicalreferenced"][0]),
        }

    def _no_dependents(self, dataset: str):
        """断言数据集无快照或从属数据集。"""

        # List exact child/subordinate filesystem, volume and snapshot identities.
        result = self._zfs("list", "-H", "-r", "-t", "filesystem,volume,snapshot", "-o", "name", dataset)
        if result.stdout.splitlines() != [dataset]:
            raise ManagedVolumeBackendError("ZFS dataset has snapshots or dependent datasets")

    @staticmethod
    def _dead_mount_namespace(process: Path) -> bool:
        """mountinfo 读取返回 EINVAL 可能意味着僵尸进程已释放其命名空间。

        要求两次匹配的身份（PID starttime）且挂载命名空间缺失。
        权限失败或存活/被复用的 PID 一律不放行。
        """

        def identity():
            """读取进程状态与启动时间。"""

            # comm may contain spaces/parentheses; fields after its last ')'
            # begin with state (field 3); starttime is field 22.
            raw = (process / "stat").read_text(encoding="utf-8")
            fields = raw.rsplit(")", 1)[1].split()
            return fields[0], fields[19]
        try:
            before = identity()
            if before[0] not in {"Z", "X", "x"}:
                return False
            try:
                (process / "ns/mnt").readlink()
            except FileNotFoundError:
                pass
            else:
                return False
            return identity() == before
        except (FileNotFoundError, ProcessLookupError):
            # A re-used PID is not a disappearance: require the proc directory
            # itself to be gone rather than assuming a missing subfile is safe.
            return not process.exists()
        except (OSError, ValueError, IndexError):
            return False

    def _no_foreign_mounts(self, dataset: str, path: Path, *, allow_expected: bool,
                           proc_root: Path = Path("/proc"), expected_tmp: MountEntry | None = None):
        """扫描全部 PID 挂载命名空间，断言无外来挂载。"""

        if expected_tmp is not None and (
            not allow_expected
            or path != self.layout.mount_path(_uuid(path.name))
            or expected_tmp.target != str(self.layout.control_root / "runtime-tmp" / path.name)
        ):
            raise ManagedVolumeBackendError("workspace tmp alias requires the exact mounted dataset")
        # The helper sees all host PID mount namespaces. Mountinfo repeats the
        # same kernel table for every task sharing a mount namespace and root;
        # avoid reading it hundreds of times without weakening foreign checks.
        def scan(process: Path) -> bool:
            """扫描单个进程的 mountinfo 并拒绝外来 zfs 挂载。"""

            try:
                lines = (process / "mountinfo").read_text(encoding="utf-8").splitlines()
            except (FileNotFoundError, ProcessLookupError):
                return False
            except OSError as error:
                if error.errno == errno.EINVAL and self._dead_mount_namespace(process):
                    return False
                raise ManagedVolumeBackendError("ZFS mount namespaces cannot be verified") from error
            for line in lines:
                fields = line.split()
                try:
                    separator = fields.index("-")
                except ValueError:
                    raise ManagedVolumeBackendError("ZFS mount namespace information differs")
                if len(fields) <= separator + 2 or fields[separator+1:separator+3] != ["zfs", dataset]:
                    continue
                if allow_expected and fields[3] == "/" and fields[4] == str(path):
                    continue
                # Only an already verified host control alias is allowed during
                # detachment. Container /tmp (or any other alias) still blocks.
                if expected_tmp is not None and self.runtime_tmp.matches(
                    MountEntry.parse(line), dataset, Path(expected_tmp.target), root=expected_tmp.root
                ):
                    continue
                raise ManagedVolumeBackendError("ZFS dataset has a foreign or active bind mount")
            return True

        groups: dict[tuple[int, int, int, int, int], tuple[_MountScope, list[Path]]] = {}
        try:
            for process in proc_root.iterdir():
                if not process.name.isdecimal():
                    continue
                scope = _open_mount_scope(process)
                if scope is None:
                    scan(process)  # fail closed exactly as before for an unverified task
                    continue
                group = groups.get(scope.key)
                if group is not None:
                    group[1].append(process)
                    scope.close()
                elif len(groups) < _MAX_PINNED_MOUNT_SCOPES:
                    groups[scope.key] = (scope, [process])
                else:
                    scope.close()
                    scan(process)  # bounded descriptors even on large hosts

            for key, (_, members) in groups.items():
                # Read the latest representative after enumeration so the
                # accepted table is not stale from the start of a long scan.
                representative = members[-1]
                if (not _scope_matches(representative, key) or not scan(representative)
                        or not _scope_matches(representative, key)):
                    # PID reuse, setns, chroot, namespace exit or unavailable
                    # identity: individually read every member, never skip.
                    for process in members:
                        scan(process)
                    continue
                for process in members[:-1]:
                    if not _scope_matches(process, key):
                        scan(process)
        finally:
            for scope, _ in groups.values():
                scope.close()

    def _mount(self, dataset: str, path: Path, *, expected: bool, read_only: bool | None = None):
        """用 findmnt 校验挂载状态与身份。"""

        result = self.runner("/usr/bin/findmnt", ("-rn", "-o", "SOURCE,TARGET,FSTYPE,OPTIONS", "--mountpoint", str(path)))
        if not expected:
            if result.returncode not in {1, 32} or result.stdout.strip():
                raise ManagedVolumeBackendError("ZFS mountpoint is unexpectedly mounted")
            return
        if result.returncode or len(result.stdout.splitlines()) != 1:
            raise ManagedVolumeBackendError("ZFS mount is not visible")
        fields = result.stdout.strip().split()
        if len(fields) != 4 or fields[:3] != [dataset, str(path), "zfs"]:
            raise ManagedVolumeBackendError("ZFS mount identity differs")
        opts = set(fields[3].split(","))
        if read_only is not None and (("ro" in opts) != read_only or ("rw" in opts) == read_only):
            raise ManagedVolumeBackendError("ZFS mount mode differs")

    def create(self, record: ManagedVolumeRecord) -> None:
        """幂等创建数据集（已有时仅校验）。"""

        self._parent()
        dataset, path = self._identity(record)
        # A failed list cannot prove non-existence; create never overwrites anything.
        if self.exists(record):
            # Idempotent only for an already-owned, fully configured detached candidate.
            _, _, values = self._properties(record)
            if values["mounted"]:
                raise ManagedVolumeBackendError("ZFS existing dataset is mounted")
            self._mount(dataset, path, expected=False)
            return
        self._mount(dataset, path, expected=False)
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            raise ManagedVolumeBackendError("ZFS mountpoint is not empty")
        properties = {**_FIXED, _OWNER: record.workspace_id, _VOLUME: record.volume_id, _INITIALIZED: "0",
                      "mountpoint": self._mountpoint_property(path), "refquota": str(record.bytes_logical_limit),
                      "refreservation": "none"}
        args = tuple(item for key, val in properties.items() for item in ("-o", f"{key}={val}"))
        self._zfs("create", "-u", *args, dataset)
        self._properties(record)

    def inspect(self, record: ManagedVolumeRecord, *, geometry=True) -> dict:
        """读取属性并校验挂载一致性。"""

        dataset, path, values = self._properties(record, geometry=geometry)
        self._mount(dataset, path, expected=values["mounted"])
        return values

    def attach(self, record: ManagedVolumeRecord, *, read_only: bool = False) -> Path:
        """挂载数据集：校验围栏、初始化标记与属主。"""

        dataset, path, values = self._properties(record)
        if values["mounted"]:
            raise ManagedVolumeBackendError("ZFS dataset already mounted")
        self._mount(dataset, path, expected=False)
        self._no_dependents(dataset)
        self._no_foreign_mounts(dataset, path, allow_expected=False)
        _secure_directory(self.layout.mount_root)
        os.chmod(self.layout.mount_root, 0o710, follow_symlinks=False)
        _secure_directory(path)
        if any(path.iterdir()):
            raise ManagedVolumeBackendError("ZFS mountpoint is not empty")
        if not read_only and values["refreservation"]:
            self._zfs("set", "refreservation=none", dataset)
            if self._properties(record)[2]["refreservation"]:
                raise ManagedVolumeBackendError("ZFS dataset reservation was not released")
        self._zfs("mount", *(("-o", "ro") if read_only else ()), dataset)
        try:
            self._mount(dataset, path, expected=True, read_only=read_only)
            if not values["initialized"]:
                if read_only or any(path.iterdir()):
                    raise ManagedVolumeBackendError("ZFS uninitialized dataset is not empty or writable")
                os.chown(path, record.uid, record.gid, follow_symlinks=False)
                os.chmod(path, 0o700, follow_symlinks=False)
                self._zfs("set", f"{_INITIALIZED}=1", dataset)
                if not self._properties(record)[2]["initialized"]:
                    raise ManagedVolumeBackendError("ZFS initialization marker differs")
        except BaseException:
            self._zfs("unmount", dataset)
            raise
        return path

    def verify(self, record: ManagedVolumeRecord, *, read_only: bool = False) -> dict:
        """校验数据集处于挂载状态。"""

        dataset, path, values = self._properties(record)
        if not values["mounted"]:
            raise ManagedVolumeBackendError("ZFS dataset is not mounted")
        self._mount(dataset, path, expected=True, read_only=read_only)
        return values

    def prepare_runtime_tmp(self, record: ManagedVolumeRecord) -> Path | None:
        """为活动写入者准备受限 runtime tmp 别名。"""

        dataset, path, values = self._properties(record)
        if not values["mounted"] or record.state != "ready" or record.writer_epoch < 1:
            raise ManagedVolumeBackendError("workspace tmp requires the active fenced ZFS writer")
        self._mount(dataset, path, expected=True, read_only=False)
        # No user container should be alive yet. A retry can retain only an
        # exact previously verified alias, never foreign or container mounts.
        existing = self.runtime_tmp.existing(record, dataset, path)
        self._no_foreign_mounts(dataset, path, allow_expected=True, expected_tmp=existing)
        try:
            return self.runtime_tmp.prepare(record, dataset, path)
        except TmpMountUnsupported:
            _logger.warning("ZFS workspace uses secure tmpfs fallback: restricted tmp mount unavailable")
            return None

    def detach(self, record: ManagedVolumeRecord) -> None:
        """卸载数据集：先解除 tmp 别名再断言无残留。"""

        dataset, path, values = self._properties(record)
        if values["mounted"]:
            self._mount(dataset, path, expected=True)
            existing = self.runtime_tmp.existing(record, dataset, path)
            self._no_foreign_mounts(dataset, path, allow_expected=True, expected_tmp=existing)
            if existing is not None:
                self.runtime_tmp.detach(record, dataset, path)
                self._no_foreign_mounts(dataset, path, allow_expected=True)
            self._zfs("unmount", dataset)  # never force an active or foreign mount
        self._mount(dataset, path, expected=False)
        self._no_foreign_mounts(dataset, path, allow_expected=False)
        if self._properties(record)[2]["mounted"]:
            raise ManagedVolumeBackendError("ZFS dataset still mounted")

    def resize(self, record: ManagedVolumeRecord, new_bytes: int, *, restore: bool=False) -> None:
        """在未挂载时调整 refquota/refreservation。"""

        # Agent journals both old and target before calling. Intermediate values are
        # only accepted if equal to one of these two authenticated limits.
        ManagedVolumeGeometry(new_bytes, record.inodes_logical_limit)
        dataset, path, values = self._properties(record, geometry=False)
        if values["mounted"]:
            raise ManagedVolumeBackendError("active ZFS writer prevents quota change")
        self._mount(dataset, path, expected=False)
        self._no_dependents(dataset)
        self._no_foreign_mounts(dataset, path, allow_expected=False)
        old = record.bytes_logical_limit
        if values["refquota"] not in {old, new_bytes} or values["refreservation"] not in {0, old, new_bytes}:
            raise ManagedVolumeBackendError("ZFS quota transition differs")
        target = old if restore else new_bytes
        if values["referenced"] >= target and values["refquota"] != target:
            raise ManagedVolumeBackendError("ZFS referenced usage equals or exceeds target quota")
        if values["refreservation"]:
            self._zfs("set", "refreservation=none", dataset)
        if values["refquota"] != target:
            self._zfs("set", f"refquota={target}", dataset)
        updated = replace(record, bytes_logical_limit=target)
        if self._properties(updated)[2]["refreservation"]:
            raise ManagedVolumeBackendError("ZFS dataset reservation was not released")

    def verify_empty_quarantine(self, record: ManagedVolumeRecord) -> None:
        """证明从未初始化的隔离数据集是空置且未挂载的。

        不改变其所有权、初始化标记或数据。
        """

        if record.state != "quarantined" or record.writer_epoch or record.read_only:
            raise ManagedVolumeBackendError("ZFS quarantine recovery identity differs")
        dataset, path, values = self._properties(record)
        if values["mounted"] or values["initialized"]:
            raise ManagedVolumeBackendError("quarantined ZFS dataset is not disposable or recoverable")
        self._mount(dataset, path, expected=False)
        self._no_dependents(dataset)
        self._no_foreign_mounts(dataset, path, allow_expected=False)
        _secure_directory(self.layout.mount_root)
        os.chmod(self.layout.mount_root, 0o710, follow_symlinks=False)
        _secure_directory(path)
        if any(path.iterdir()):
            raise ManagedVolumeBackendError("ZFS mountpoint is not empty")
        self._zfs("mount", "-o", "ro", dataset)
        try:
            self._mount(dataset, path, expected=True, read_only=True)
            if any(path.iterdir()):
                raise ManagedVolumeBackendError("quarantined ZFS dataset contains data")
        finally:
            self.detach(record)
        self._no_dependents(dataset)
        self._no_foreign_mounts(dataset, path, allow_expected=False)

    def delete(self, record: ManagedVolumeRecord) -> None:
        """销毁数据集：仅允许无活动写入者的状态。"""

        if not self.exists(record):
            return
        dataset, path, values = self._properties(record)
        if values["mounted"] or record.state == "ready" or record.writer_epoch:
            raise ManagedVolumeBackendError("active ZFS dataset cannot be destroyed")
        self._mount(dataset, path, expected=False)
        self._no_dependents(dataset)
        self._no_foreign_mounts(dataset, path, allow_expected=False)
        if record.state == "quarantined":
            self.verify_empty_quarantine(record)
        # Never use force, -r or -R. Refuse any unexpected dependent object.
        self._zfs("destroy", dataset)
        _remove_owned_mount_directory(path)


class ZfsDatasetClient:
    """ZFS 宿主助手 Unix socket 客户端。"""

    def __init__(self, socket_path: Path):
        """校验 socket 路径。"""

        if not socket_path.is_absolute() or socket_path.is_symlink():
            raise ManagedVolumeBackendError("ZFS helper socket path is invalid")
        self.socket_path = socket_path

    def _call(self, action: str, record=None, **kwargs):
        """经 Unix socket 发起一次助手 RPC。"""

        request = {"action": action, **kwargs}
        if record is not None:
            request["record"] = record.to_json()
        raw = json.dumps(request, separators=(",", ":")).encode() + b"\n"
        if len(raw) > _RPC_MAX:
            raise ManagedVolumeBackendError("ZFS helper request is too large")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(120)
                conn.connect(str(self.socket_path))
                conn.sendall(raw)
                with conn.makefile("rb") as stream:
                    response = json.loads(stream.readline(_RPC_MAX + 1))
        except (OSError, ValueError) as error:
            raise ManagedVolumeBackendError("ZFS host helper unavailable") from error
        if not isinstance(response, dict) or set(response) != {"ok", "value"} or response["ok"] is not True:
            raise ManagedVolumeBackendError(str(response.get("value", "ZFS host operation failed")) if isinstance(response, dict) else "ZFS host operation failed")
        return response["value"]

    def health(self):
        """健康检查。"""

        return self._call("health")

    def exists(self, record):
        """检查数据集是否存在。"""

        return self._call("exists", record)

    def create(self, record):
        """创建数据集。"""

        self._call("create", record)

    def inspect(self, record, *, geometry=True):
        """读取数据集属性。"""

        return self._call("inspect", record, geometry=geometry)

    def attach(self, record, *, read_only=False):
        """挂载数据集。"""

        return Path(self._call("attach", record, read_only=read_only))

    def verify(self, record, *, read_only=False):
        """校验数据集挂载状态。"""

        return self._call("verify", record, read_only=read_only)

    def prepare_runtime_tmp(self, record):
        """准备受限 runtime tmp 别名。"""

        value = self._call("prepare_runtime_tmp", record)
        return None if value is None else Path(value)

    def detach(self, record):
        """卸载数据集。"""

        self._call("detach", record)

    def delete(self, record):
        """销毁数据集。"""

        self._call("delete", record)

    def verify_empty_quarantine(self, record):
        """验证空置隔离数据集。"""

        self._call("verify_empty_quarantine", record)

    def resize(self, record, new_bytes, *, restore=False):
        """调整数据集配额。"""

        self._call("resize", record, new_bytes=new_bytes, restore=restore)


def _dispatch(manager: ZfsDatasetManager, value: object):
    """校验并分发助手 RPC 请求到管理器动作。"""

    if not isinstance(value, dict) or type(value.get("action")) is not str:
        raise ManagedVolumeBackendError("invalid ZFS helper request")
    action = value["action"]
    if action == "health" and set(value) == {"action"}:
        manager._parent()
        return {"parent": manager.parent, "data_root": str(manager.layout.data_root)}
    extras = {"attach": {"read_only"}, "verify": {"read_only"}, "inspect": {"geometry"}, "resize": {"new_bytes", "restore"}}
    if action not in {"exists", "create", "attach", "verify", "inspect", "resize", "detach", "delete", "verify_empty_quarantine", "prepare_runtime_tmp"} or set(value) != {"action", "record"} | extras.get(action, set()):
        raise ManagedVolumeBackendError("invalid ZFS helper operation")
    record = ManagedVolumeRecord.from_json(value["record"])
    kwargs = {key: value[key] for key in extras.get(action, set())}
    if any(type(kwargs[key]) is not bool for key in set(kwargs) & {"read_only", "geometry", "restore"}) or ("new_bytes" in kwargs and type(kwargs["new_bytes"]) is not int):
        raise ManagedVolumeBackendError("invalid ZFS helper arguments")
    result = getattr(manager, action)(record, **kwargs)
    return str(result) if isinstance(result, Path) else result


def serve(parent: str, data_root: Path, socket_path: Path) -> None:
    """启动可信 ZFS 宿主服务：root-only socket 与单线程分发。"""

    if os.geteuid() != 0 or not socket_path.is_absolute() or socket_path.is_symlink():
        raise ManagedVolumeBackendError("ZFS helper requires a root-owned Unix socket")
    if socket_path.parent.resolve(strict=False) != socket_path.parent:
        raise ManagedVolumeBackendError("ZFS helper socket directory is unsafe")
    _secure_directory(socket_path.parent)
    if socket_path.parent.stat().st_uid != 0 or socket_path.parent.stat().st_mode & 0o077:
        raise ManagedVolumeBackendError("ZFS helper socket directory must be private and root-owned")
    if socket_path.exists():
        info = socket_path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
            raise ManagedVolumeBackendError("ZFS helper socket identity differs")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(1)
            try:
                conn.connect(str(socket_path))
            except ConnectionRefusedError:
                socket_path.unlink()
            except OSError as error:
                raise ManagedVolumeBackendError("ZFS helper socket liveness cannot be verified") from error
            else:
                raise ManagedVolumeBackendError("ZFS helper is already running")
    manager = ZfsDatasetManager(parent, data_root)
    manager._parent()

    class Handler(socketserver.StreamRequestHandler):
        """socket 请求处理器：校验 root 对端并回送结果。"""

        def handle(self):
            """处理一条 RPC：鉴权、分发、回写结果。"""

            self.connection.settimeout(120)
            try:
                _, uid, _ = struct.unpack("3i", self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
                if uid != 0:
                    raise ManagedVolumeBackendError("ZFS helper requires a trusted root peer")
                raw = self.rfile.readline(_RPC_MAX + 1)
                if len(raw) > _RPC_MAX or not raw.endswith(b"\n"):
                    raise ManagedVolumeBackendError("invalid ZFS helper request size")
                result = {"ok": True, "value": _dispatch(manager, json.loads(raw))}
            except (ManagedVolumeBackendError, ValueError, OSError, subprocess.SubprocessError) as error:
                result = {"ok": False, "value": str(error) if isinstance(error, ManagedVolumeBackendError) else "ZFS host operation failed"}
            self.wfile.write(json.dumps(result, separators=(",", ":")).encode() + b"\n")

    # Single-threaded host service: dataset changes are serialized. Socket only
    # becomes visible inside a root-owned 0700 directory.
    def stop_handler(_signum, _frame):
        """SIGTERM 处理：以 SystemExit 结束服务。"""

        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop_handler)
    try:
        with socketserver.UnixStreamServer(str(socket_path), Handler) as server:
            os.chmod(socket_path, 0o600)
            server.serve_forever()
    finally:
        if socket_path.is_socket():
            socket_path.unlink()


class ZfsManagedVolumeBackend(PortableManagedVolumeBackend):
    """基于 ZFS 数据集的托管卷后端。"""

    def __init__(self, *, layout, manager, **kwargs):
        """保存数据集管理器。"""

        super().__init__(layout=layout, **kwargs)
        self.manager = manager

    def _write_record(self, record):
        """写入记录时强制 zfs_dataset 后端。"""

        return super()._write_record(replace(record, storage_backend="zfs_dataset", loop_device=""))

    def _read_record_unlocked(self, workspace_id):
        """读取记录并校验后端身份。"""

        record = super()._read_record_unlocked(workspace_id)
        if record is not None and (record.storage_backend != "zfs_dataset" or record.workspace_id != workspace_id):
            raise ManagedVolumeBackendError("ZFS volume state differs; explicit migration required")
        return record

    def _run_helper(self, action, record, *, maintenance_id=None, read_only=False):
        """执行数据集生命周期动作并返回状态。"""

        from types import SimpleNamespace
        record = replace(record, storage_backend="zfs_dataset", loop_device="")
        if action == "create":
            self.manager.create(record)
            state = "formatted"
        elif action == "attach":
            path = self.manager.attach(record, read_only=read_only)
            if path != self._layout.mount_path(record.workspace_id):
                raise ManagedVolumeBackendError("ZFS helper mount path differs")
            state = "mounted"
        elif action == "inspect":
            state = "mounted" if self.manager.inspect(record)["mounted"] else "detached"
        elif action in {"verify", "sync"}:
            self.manager.verify(record, read_only=read_only)
            state = "verified" if action == "verify" else "synced"
        elif action == "detach":
            self.manager.detach(record)
            state = "detached"
        else:
            raise ManagedVolumeBackendError("unsupported ZFS helper action")
        return SimpleNamespace(state=state, loop_device="")

    def prepare_runtime_tmp(self, workspace_id: str, *, writer_epoch: int) -> Path | None:
        """校验写入者围栏后准备 runtime tmp。"""

        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if (
                record is None or record.state != "ready" or record.read_only
                or record.writer_epoch != writer_epoch
            ):
                raise ManagedVolumeBackendError("workspace tmp writer differs")
            target = self.manager.prepare_runtime_tmp(record)
            expected = self._layout.control_root / "runtime-tmp" / workspace_id
            if target is not None and target != expected:
                raise ManagedVolumeBackendError("workspace tmp alias path differs")
            return target

    def _resize_journal(self, wid):
        """返回 resize 日志文件路径。"""

        return self._layout.state_path(wid) / "zfs-resize.json"

    def _restore_resize(self, record):
        """按 resize 日志回滚或确认配额变更。"""

        path = self._resize_journal(record.workspace_id)
        if not path.exists():
            return
        if path.is_symlink() or path.stat().st_size > 4096:
            raise ManagedVolumeBackendError("ZFS resize journal invalid")
        data = json.loads(path.read_text())
        if set(data) != {"volume_id", "old", "target"} or data["volume_id"] != record.volume_id:
            raise ManagedVolumeBackendError("ZFS resize journal identity differs")
        if record.bytes_logical_limit == data["target"]:
            self.manager.inspect(record)
        elif record.bytes_logical_limit == data["old"]:
            self.manager.resize(record, data["target"], restore=True)
        else:
            raise ManagedVolumeBackendError("ZFS resize journal geometry differs")
        path.unlink()
        _fsync_directory(path.parent)

    def _resize_unlocked(self, original, geometry):
        """带日志的配额变更：先校验再写日志并执行。"""

        self._restore_resize(original)
        if geometry.bytes_logical_limit == original.bytes_logical_limit:
            return self._write_record(replace(original, inodes_logical_limit=geometry.inodes_logical_limit))
        data = {"volume_id": original.volume_id, "old": original.bytes_logical_limit, "target": geometry.bytes_logical_limit}
        path = self._resize_journal(original.workspace_id)
        # On quota overage do not open a journal or change properties.
        props = self.manager.inspect(original)
        if props["mounted"] or props["referenced"] >= geometry.bytes_logical_limit:
            raise ManagedVolumeBackendError("ZFS referenced usage equals or exceeds target quota")
        _atomic_json(path, data, mode=0o600)
        try:
            self.manager.resize(original, geometry.bytes_logical_limit)
        except ManagedVolumeBackendError:
            self._restore_resize(original)
            raise
        updated = self._write_record(replace(original, bytes_logical_limit=geometry.bytes_logical_limit,
                                             inodes_logical_limit=geometry.inodes_logical_limit))
        self._restore_resize(updated)
        return updated

    def _reconcile_replacement_unlocked(self, record):
        """对账替换日志：完成或回滚迁移中的替换。"""

        self._restore_resize(record)
        path = self._replacement_path(record.workspace_id)
        if not path.exists():
            return record
        if path.is_symlink() or path.stat().st_size > 128*1024:
            raise ManagedVolumeBackendError("ZFS replacement journal invalid")
        data = json.loads(path.read_text())
        if set(data) != {"schema_version", "stage", "operation_id", "original", "target"} or data["schema_version"] != 1:
            raise ManagedVolumeBackendError("ZFS replacement journal invalid")
        _uuid(data["operation_id"])
        original = ManagedVolumeRecord.from_json(data["original"])
        target = ManagedVolumeRecord.from_json(data["target"])
        if (original.workspace_id != record.workspace_id or target.workspace_id != record.workspace_id
            or original.volume_id == target.volume_id or original.storage_backend != "zfs_dataset"
            or target.storage_backend != "zfs_dataset" or data["stage"] not in {"allocating", "mounted", "swapping", "swapped"}):
            raise ManagedVolumeBackendError("ZFS replacement identity differs")
        if record.volume_id == original.volume_id:
            if self.manager.exists(target):
                self.manager.detach(target)
                self.manager.delete(target)
            record = self._write_record(replace(original, state="formatted", writer_epoch=0))
        elif record.volume_id == target.volume_id and data["stage"] in {"swapping", "swapped"}:
            if self.manager.inspect(target)["mounted"]:
                raise ManagedVolumeBackendError("ZFS replacement still mounted")
            self.manager.delete(original)
            record = self._write_record(replace(target, state="formatted", writer_epoch=0))
        else:
            raise ManagedVolumeBackendError("ZFS replacement authority differs")
        path.unlink()
        _fsync_directory(path.parent)
        return record

    def attach(self, *, geometry, workspace_id, uid, gid, writer_epoch):
        """挂载前对账日志并处理隔离恢复。"""

        if self._resize_journal(workspace_id).exists() or self._replacement_path(workspace_id).exists():
            with self._lock(workspace_id):
                record = self._read_record_unlocked(workspace_id)
                if record is None:
                    raise ManagedVolumeBackendError("ZFS resize journal has no record")
                self._reconcile_replacement_unlocked(record)
        if self._layout.state_path(workspace_id).exists():
            with self._lock(workspace_id, create=False):
                record = self._read_record_unlocked(workspace_id)
                if record is not None and record.state == "quarantined":
                    if (type(writer_epoch) is not int or writer_epoch < 1 or record.writer_epoch
                            or record.read_only or record.uid != uid or record.gid != gid
                            or record.geometry != geometry
                            or self._resize_journal(workspace_id).exists()
                            or self._replacement_path(workspace_id).exists()):
                        raise ManagedVolumeBackendError("ZFS quarantine recovery fence differs")
                    self.manager.verify_empty_quarantine(record)
                    self._write_record(replace(record, state="formatted"))
                    logging.getLogger(__name__).info("Recovered vacant uninitialized ZFS quarantine workspace=%s volume=%s fence=%s", workspace_id, record.volume_id, writer_epoch)
        return super().attach(geometry=geometry, workspace_id=workspace_id, uid=uid, gid=gid, writer_epoch=writer_epoch)

    def _recover_transient_unlocked(self, record):
        """恢复 allocating 瞬态：成功转 formatted，失败转隔离。"""

        if record.state == "allocating":
            try:
                self.manager.create(record)
                return self._write_record(replace(record, state="formatted"))
            except ManagedVolumeBackendError:
                return self._write_record(replace(record, state="quarantined", writer_epoch=0))
        return super()._recover_transient_unlocked(record)

    def usage(self, workspace_id):
        """测量挂载用量并写入 usage 记录。"""

        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if record is None or record.state != "ready":
                raise ManagedVolumeBackendError("ZFS dataset usage requires a mounted writer")
            props = self.manager.verify(record)
            measurement = _measure_live_loop_tree(self._layout.mount_path(workspace_id))
            previous = self._read_usage_unlocked(workspace_id)
            return self._write_usage_unlocked(ManagedVolumeUsage(
                schema_version=1, workspace_id=workspace_id, volume_id=record.volume_id,
                logical_bytes_used=measurement.logical_bytes_used, physical_bytes_used=props["referenced"],
                inodes_used=measurement.inodes_used, generation=1 if previous is None else previous.generation+1,
                measured_at=int(self._clock()), delivered_generation=0 if previous is None else previous.delivered_generation))

    @contextmanager
    def replacement_mount(self, workspace_id, operation_id, *, geometry=None):
        """替换卷迁移上下文：journal 驱动的阶段化切换。"""

        _uuid(workspace_id); _uuid(operation_id)
        with self._lock(workspace_id, create=False):
            original = self._read_record_unlocked(workspace_id)
            if original is None or original.state != "formatted" or original.writer_epoch:
                raise ManagedVolumeBackendError("ZFS dataset writer must be absent for replacement")
            if self._replacement_path(workspace_id).exists() or self._resize_journal(workspace_id).exists():
                raise ManagedVolumeBackendError("ZFS replacement already pending")
            target_geometry = geometry or original.geometry
            if not isinstance(target_geometry, ManagedVolumeGeometry):
                raise ManagedVolumeBackendError("ZFS replacement geometry invalid")
            vid = str(self._uuid_factory())
            target = replace(original, volume_id=vid, image_name=f"{vid}.img", state="formatted",
                             bytes_logical_limit=target_geometry.bytes_logical_limit,
                             inodes_logical_limit=target_geometry.inodes_logical_limit)
            path = self._replacement_path(workspace_id)
            def journal(stage):
                """原子写替换日志。"""

                _atomic_json(path, {"schema_version": 1, "stage": stage, "operation_id": operation_id,
                                   "original": original.to_json(), "target": target.to_json()}, mode=0o600)
            journal("allocating")
            migrating = self._write_record(replace(original, state="migrating"))
            try:
                self.manager.create(target)
                mount = self.manager.attach(target)
                if mount != self._layout.mount_path(workspace_id):
                    raise ManagedVolumeBackendError("ZFS replacement mount path differs")
                journal("mounted")
                try:
                    yield ManagedVolumeAttachment(workspace_id, vid, mount, "", 0)
                finally:
                    self.manager.detach(target)
            except BaseException:
                self._reconcile_replacement_unlocked(migrating)
                raise
            journal("swapping")
            record = self._write_record(target)
            journal("swapped")
            self._reconcile_replacement_unlocked(record)

    def delete_volume(self, workspace_id, *, expected_volume_id):
        """销毁卷并清理状态目录。"""

        _uuid(workspace_id); _uuid(expected_volume_id)
        if not self._layout.state_path(workspace_id).exists():
            return
        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if (record is None or record.volume_id != expected_volume_id or record.state not in {"formatted", "quarantined"}
                    or record.writer_epoch or record.read_only):
                raise ManagedVolumeBackendError("ZFS dataset is not disposable")
            if record.state == "quarantined":
                values = self.manager.inspect(record)
                if values["mounted"] or values["initialized"]:
                    raise ManagedVolumeBackendError("quarantined ZFS dataset is not disposable")
            if self._resize_journal(workspace_id).exists() or self._replacement_path(workspace_id).exists():
                raise ManagedVolumeBackendError("ZFS pending transition prevents delete")
            parent = self._layout.state_path(workspace_id)
            if {p.name for p in parent.iterdir()} - {"volume.json", "usage.json", "operation.lock"}:
                raise ManagedVolumeBackendError("ZFS state contains unknown entries")
            self.manager.delete(record)
            self._record_path(workspace_id).unlink()
            self._usage_path(workspace_id).unlink(missing_ok=True)
            (parent / "operation.lock").unlink()
            parent.rmdir()
            _fsync_directory(self._layout.state_root)


def verify_zfs_backend(*, data_root: Path, manager, docker_executable: str, agent_image: str):
    """真实原生配额 + 非 root 同级 bind 探测；不校验 inode 配额。"""

    from .managed_volume_backend import SubprocessDockerCommandRunner
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", agent_image):
        raise ManagedVolumeBackendError("ZFS probe requires immutable Agent image")
    layout = ManagedVolumeLayout.from_data_root(data_root)
    wid, vid = str(uuid4()), str(uuid4())
    record = ManagedVolumeRecord.from_json({
        "schema_version": 2, "format_version": "managed-volume.v1",
        "workspace_id": wid, "volume_id": vid, "image_name": f"{vid}.img", "mount_name": wid,
        "bytes_logical_limit": 32*1024**2, "inodes_logical_limit": 2048, "uid": 1000, "gid": 1000,
        "writer_epoch": 0, "loop_device": "", "read_only": False, "state": "formatted",
        "updated_at": 0, "storage_backend": "zfs_dataset",
    })
    manager.create(record)
    try:
        path = manager.attach(record)
        try:
            if path != layout.mount_path(wid):
                raise ManagedVolumeBackendError("ZFS probe mount path differs")
            script = ("import os,errno; from pathlib import Path; p=Path('/probe'); "
                      "(p/'marker').write_bytes(b'zfs-probe'); "
                      "\ntry:\n with (p/'payload').open('wb') as f:\n  for _ in range(48):\n   f.write(os.urandom(1048576)); f.flush(); os.fsync(f.fileno())"
                      "\nexcept OSError as e:\n assert e.errno in (errno.ENOSPC,errno.EDQUOT),e; n=(p/'payload').stat().st_size; assert 24*1048576<=n<=32*1048576,n; print('ZFS_QUOTA_OK')"
                      "\nelse:\n raise RuntimeError('quota not enforced')")
            result = SubprocessDockerCommandRunner().run((docker_executable, "run", "--rm", "--pull=never",
                "--network=none", "--read-only", "--cap-drop=ALL", "--user=1000:1000",
                "--cpus", "0.5", "--memory", "128m", "--memory-swap", "128m", "--pids-limit", "32",
                "--security-opt=no-new-privileges:true", "--mount", f"type=bind,src={path},dst=/probe",
                agent_image, "python3", "-I", "-c", f"exec({script!r})"), timeout=90)
            if result.returncode or result.stdout.strip() != "ZFS_QUOTA_OK" or (path/"marker").read_bytes() != b"zfs-probe":
                raise ManagedVolumeBackendError("ZFS quota or Docker mount visibility probe failed")
            manager.verify(record)
        finally:
            manager.detach(record)
    finally:
        manager.delete(record)


def main():
    """CLI 入口：解析参数并启动宿主服务。"""

    parser = argparse.ArgumentParser(description="Trusted native ZFS workspace helper")
    parser.add_argument("--parent", required=True)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    args = parser.parse_args()
    serve(args.parent, args.data_root, args.socket)


if __name__ == "__main__":
    main()
