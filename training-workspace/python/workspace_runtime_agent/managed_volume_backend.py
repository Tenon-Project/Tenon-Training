"""托管卷后端：Docker 命名卷与本地 loop 卷的记录、挂载、用量与迁移编排。"""

from __future__ import annotations

import fcntl
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator, Protocol
from uuid import UUID, uuid4

from .managed_volume_contracts import (
    MANAGED_VOLUME_FORMAT_VERSION,
    MANAGED_VOLUME_SCHEMA_VERSION,
    ManagedVolumeContractError,
    ManagedVolumeGeometry,
    ManagedVolumeHelperRequest,
    ManagedVolumeHelperResult,
    ManagedVolumeLayout,
    ManagedVolumeRecord,
)


_HELPER_TIMEOUT_SECONDS = 120.0
_MAXIMUM_HELPER_OUTPUT_BYTES = 64 * 1024
_IMAGE_REFERENCE = re.compile(r"^(?:[^\s@]+@sha256:|sha256:)[0-9a-f]{64}$")
_OPEN_DIRECTORY = os.O_DIRECTORY
_OPEN_NOFOLLOW = os.O_NOFOLLOW
_VOLUME_USAGE_SCANNER = (
    "import json,os,stat; root='/workspace'; logical=0; physical=0; seen=set(); "
    "stack=[root]; "
    "\nwhile stack:\n"
    " current=stack.pop(); metadata=os.lstat(current); identity=(metadata.st_dev,metadata.st_ino)\n"
    " if identity in seen: continue\n"
    " seen.add(identity); physical+=metadata.st_blocks*512\n"
    " if stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode): logical+=metadata.st_size\n"
    " elif stat.S_ISDIR(metadata.st_mode):\n"
    "  with os.scandir(current) as entries:\n"
    "   for entry in entries: stack.append(entry.path)\n"
    " elif stat.S_ISSOCK(metadata.st_mode) or stat.S_ISFIFO(metadata.st_mode): continue\n"
    " else: raise RuntimeError('unsupported entry')\n"
    "print(json.dumps({'logical_bytes_used':logical,'physical_bytes_used':physical,'inodes_used':len(seen)},separators=(',',':')))"
)


def _workspace_directory_initializer(uid: int, gid: int) -> str:
    """生成工作区目录初始化脚本（幂等、拒符号链接）。"""

    if (
        isinstance(uid, bool)
        or isinstance(gid, bool)
        or not isinstance(uid, int)
        or not isinstance(gid, int)
        or uid < 0
        or gid < 0
    ):
        raise ManagedVolumeBackendError("managed volume ownership is invalid")
    return (
        "import os,stat\n"
        "root='/workspace'\n"
        f"uid={uid}\n"
        f"gid={gid}\n"
        "paths=('project','home','code-server','code-server/config',"
        "'code-server/user-data','code-server/extensions')\n"
        "for relative in paths:\n"
        " current=root\n"
        " for part in relative.split('/'):\n"
        "  child=os.path.join(current,part)\n"
        "  try: metadata=os.lstat(child)\n"
        "  except FileNotFoundError: os.mkdir(child,0o700); metadata=os.lstat(child)\n"
        "  if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode): raise RuntimeError('workspace path is invalid')\n"
        "  current=child\n"
        "for relative in reversed(paths):\n"
        " child=os.path.join(root,relative)\n"
        " metadata=os.lstat(child)\n"
        " if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode): raise RuntimeError('workspace path is invalid')\n"
        " os.chown(child,uid,gid,follow_symlinks=False); os.chmod(child,0o700,follow_symlinks=False)\n"
    )


class ManagedVolumeBackendError(RuntimeError):
    """托管卷后端错误。"""

    pass


@dataclass(frozen=True, slots=True)
class DockerCommandResult:
    """Docker 命令执行结果。"""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, slots=True)
class ManagedVolumeMeasurement:
    """托管卷用量测量：逻辑/物理字节与 inode 数。"""

    logical_bytes_used: int
    physical_bytes_used: int
    inodes_used: int

    def __post_init__(self) -> None:
        """校验测量值非负整数。"""

        for value in (
            self.logical_bytes_used,
            self.physical_bytes_used,
            self.inodes_used,
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("managed volume measurement is invalid")


@dataclass(frozen=True, slots=True)
class ManagedVolumeUsage:
    """托管卷用量记录：代际与投递进度。"""

    schema_version: int
    workspace_id: str
    volume_id: str
    logical_bytes_used: int
    physical_bytes_used: int
    inodes_used: int
    generation: int
    measured_at: int
    delivered_generation: int

    def __post_init__(self) -> None:
        """校验用量记录 schema、身份与代际。"""

        if self.schema_version != 1:
            raise ValueError("managed volume usage schema is invalid")
        try:
            workspace_id = str(UUID(self.workspace_id))
            volume_id = str(UUID(self.volume_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("managed volume usage identity is invalid") from error
        if workspace_id != self.workspace_id or volume_id != self.volume_id:
            raise ValueError("managed volume usage identity is invalid")
        ManagedVolumeMeasurement(
            logical_bytes_used=self.logical_bytes_used,
            physical_bytes_used=self.physical_bytes_used,
            inodes_used=self.inodes_used,
        )
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 1
            or isinstance(self.measured_at, bool)
            or not isinstance(self.measured_at, int)
            or self.measured_at < 1
            or isinstance(self.delivered_generation, bool)
            or not isinstance(self.delivered_generation, int)
            or not 0 <= self.delivered_generation <= self.generation
        ):
            raise ValueError("managed volume usage generation is invalid")

    @property
    def pending(self) -> bool:
        """是否存在未投递的代。"""

        return self.delivered_generation < self.generation

    def to_json(self) -> dict[str, object]:
        """序列化为 JSON。"""

        return {
            "schema_version": self.schema_version,
            "workspace_id": self.workspace_id,
            "volume_id": self.volume_id,
            "logical_bytes_used": self.logical_bytes_used,
            "physical_bytes_used": self.physical_bytes_used,
            "inodes_used": self.inodes_used,
            "generation": self.generation,
            "measured_at": self.measured_at,
            "delivered_generation": self.delivered_generation,
        }

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeUsage:
        """从 JSON 解析并校验字段集合。"""

        fields = {
            "schema_version",
            "workspace_id",
            "volume_id",
            "logical_bytes_used",
            "physical_bytes_used",
            "inodes_used",
            "generation",
            "measured_at",
            "delivered_generation",
        }
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError("managed volume usage fields are invalid")
        return cls(**value)  # type: ignore[arg-type]


class DockerCommandRunner(Protocol):
    """Docker 命令执行器协议。"""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> DockerCommandResult:
        """执行 Docker 命令。"""

        ...


class ManagedVolumeHelper(Protocol):
    """托管卷助手协议。"""

    def run(
        self,
        request: ManagedVolumeHelperRequest,
    ) -> ManagedVolumeHelperResult:
        """执行助手请求。"""

        ...


class DockerNamedVolumeManager:
    """管理作为持久工作区存储的普通 Docker 命名卷。"""

    def __init__(self, *, docker_executable: str, scanner_image: str) -> None:
        """校验 docker 可执行文件与扫描镜像。"""

        path = Path(docker_executable)
        if (
            not path.is_absolute()
            or path.name != "docker"
            or _IMAGE_REFERENCE.fullmatch(scanner_image) is None
        ):
            raise ValueError("managed Docker volume executable is invalid")
        self._docker = docker_executable
        self._scanner_image = scanner_image
        self._runner = SubprocessDockerCommandRunner()

    @staticmethod
    def name(record: ManagedVolumeRecord) -> str:
        """返回命名卷名称。"""

        return f"sm-ws-volume-{record.volume_id}"

    def ensure(self, record: ManagedVolumeRecord) -> str:
        """创建命名卷并校验标签身份。"""

        name = self.name(record)
        result = self._runner.run((
            self._docker, "volume", "create",
            "--label", "sm.workspace.managed=true",
            "--label", f"sm.workspace.id={record.workspace_id}",
            "--label", f"sm.workspace.volume_id={record.volume_id}",
            name,
        ), timeout=_HELPER_TIMEOUT_SECONDS)
        if result.returncode != 0 or result.stdout.strip() != name:
            raise ManagedVolumeBackendError("managed Docker volume create failed")
        self.verify(record)
        return name

    def verify(self, record: ManagedVolumeRecord) -> None:
        """校验命名卷身份标签。"""

        name = self.name(record)
        inspected = self._runner.run(
            (self._docker, "volume", "inspect", name, "--format", "{{json .}}"),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        try:
            payload = json.loads(inspected.stdout)
            labels = payload["Labels"]
            options = payload["Options"]
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise ManagedVolumeBackendError("managed Docker volume inspection failed") from error
        if (
            inspected.returncode != 0
            or not isinstance(labels, dict)
            or options not in ({}, None)
            or labels != {
                "sm.workspace.managed": "true",
                "sm.workspace.id": record.workspace_id,
                "sm.workspace.volume_id": record.volume_id,
            }
        ):
            raise ManagedVolumeBackendError("managed Docker volume identity differs")

    def remove(self, record: ManagedVolumeRecord) -> None:
        """删除命名卷。"""

        self.verify(record)
        result = self._runner.run(
            (self._docker, "volume", "rm", self.name(record)),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError("managed Docker volume remove failed")

    def remove_if_present(self, record: ManagedVolumeRecord) -> bool:
        """存在时删除命名卷。"""

        name = self.name(record)
        result = self._runner.run(
            (
                self._docker,
                "volume",
                "ls",
                "--quiet",
                "--filter",
                f"name={name}",
            ),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError("managed Docker volume lookup failed")
        if name not in result.stdout.splitlines():
            return False
        self.remove(record)
        return True

    def measure(self, record: ManagedVolumeRecord) -> ManagedVolumeMeasurement:
        """在只读容器内扫描卷用量。"""

        self.verify(record)
        name = self.name(record)
        result = self._runner.run(
            (
                self._docker,
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--security-opt=no-new-privileges:true",
                "--cap-drop=ALL",
                "--cap-add=DAC_READ_SEARCH",
                "--mount",
                f"type=volume,src={name},dst=/workspace,readonly,volume-nocopy",
                self._scanner_image,
                "python3",
                "-c",
                f"exec({_VOLUME_USAGE_SCANNER!r})",
            ),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError("managed Docker volume usage scan failed")
        try:
            payload = json.loads(result.stdout)
            if set(payload) != {
                "logical_bytes_used",
                "physical_bytes_used",
                "inodes_used",
            }:
                raise ValueError
            return ManagedVolumeMeasurement(
                logical_bytes_used=payload["logical_bytes_used"],
                physical_bytes_used=payload["physical_bytes_used"],
                inodes_used=payload["inodes_used"],
            )
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ManagedVolumeBackendError("managed Docker volume usage is invalid") from error

    def initialize_workspace(self, record: ManagedVolumeRecord) -> None:
        """初始化工作区目录属主与权限。"""

        self.verify(record)
        result = self._runner.run(
            (
                self._docker,
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--security-opt=no-new-privileges:true",
                "--cap-drop=ALL",
                "--cap-add=CHOWN",
                # The initializer is intentionally idempotent.  After its first
                # successful run, managed directories are owned by the Runtime
                # uid and mode 0700.  A later retry still runs as uid 0, but
                # cap-drop=ALL removes root's ability to traverse those
                # directories unless DAC_OVERRIDE is restored explicitly.
                "--cap-add=DAC_OVERRIDE",
                "--cap-add=FOWNER",
                "--mount",
                (
                    f"type=volume,src={self.name(record)},dst=/workspace,"
                    "volume-nocopy"
                ),
                self._scanner_image,
                "python3",
                "-c",
                f"exec({_workspace_directory_initializer(record.uid, record.gid)!r})",
            ),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError(
                "managed Docker volume initialization failed"
            )
        self.verify(record)

    def export_to_directory(
        self,
        record: ManagedVolumeRecord,
        *,
        operation_id: str,
        target: Path,
    ) -> None:
        """导出卷内容到目录。"""

        self.verify(record)
        self._assert_empty_directory(target)
        container_id = self._create_maintenance_container(
            record,
            operation_id=operation_id,
            read_only=True,
        )
        try:
            self._run_copy(
                f"{container_id}:/workspace/.",
                str(target),
                action="export",
            )
        finally:
            self._remove_maintenance_container(container_id)

    def import_from_directory(
        self,
        record: ManagedVolumeRecord,
        *,
        operation_id: str,
        source: Path,
    ) -> None:
        """从目录导入卷内容并归一化属主。"""

        self.verify(record)
        if (
            not source.is_absolute()
            or source.is_symlink()
            or not source.is_dir()
            or ":" in str(source)
        ):
            raise ManagedVolumeBackendError("managed volume import source is invalid")
        container_id = self._create_maintenance_container(
            record,
            operation_id=operation_id,
            read_only=False,
        )
        try:
            self._run_copy(
                f"{source}/.",
                f"{container_id}:/workspace",
                action="import",
            )
            self._normalize_workspace_ownership(record)
        finally:
            self._remove_maintenance_container(container_id)
        self.verify(record)

    @staticmethod
    def _assert_empty_directory(path: Path) -> None:
        """校验导出目标目录为空且安全。"""

        if (
            not path.is_absolute()
            or path.is_symlink()
            or not path.is_dir()
            or any(path.iterdir())
            or ":" in str(path)
        ):
            raise ManagedVolumeBackendError("managed volume export target is invalid")

    def _create_maintenance_container(
        self,
        record: ManagedVolumeRecord,
        *,
        operation_id: str,
        read_only: bool,
    ) -> str:
        """创建维护容器。"""

        try:
            normalized_operation_id = str(UUID(operation_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ManagedVolumeBackendError(
                "managed volume maintenance operation is invalid"
            ) from error
        if normalized_operation_id != operation_id:
            raise ManagedVolumeBackendError(
                "managed volume maintenance operation is invalid"
            )
        mount = f"type=volume,src={self.name(record)},dst=/workspace,volume-nocopy"
        if read_only:
            mount += ",readonly"
        result = self._runner.run(
            (
                self._docker,
                "create",
                f"--name=sm-ws-maint-{operation_id}",
                "--label=sm.workspace.managed=true",
                f"--label=sm.workspace.id={record.workspace_id}",
                f"--label=sm.workspace.maintenance_id={operation_id}",
                "--network=none",
                "--read-only",
                "--security-opt=no-new-privileges:true",
                "--cap-drop=ALL",
                "--mount",
                mount,
                self._scanner_image,
                "/bin/true",
            ),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        container_id = result.stdout.strip()
        if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise ManagedVolumeBackendError(
                "managed volume maintenance container create failed"
            )
        return container_id

    def _remove_maintenance_container(self, container_id: str) -> None:
        """清理维护容器。"""

        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise ManagedVolumeBackendError("managed volume maintenance identity is invalid")
        result = self._runner.run(
            (self._docker, "rm", "--force", container_id),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError(
                "managed volume maintenance container cleanup failed"
            )

    def _run_copy(self, source: str, target: str, *, action: str) -> None:
        """执行 docker cp。"""

        result = self._runner.run(
            (self._docker, "cp", "--archive", source, target),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError(f"managed volume {action} failed")

    def _normalize_workspace_ownership(self, record: ManagedVolumeRecord) -> None:
        """归一化卷内全部条目属主。"""

        script = (
            "import os,stat\n"
            "root='/workspace'\n"
            f"uid={record.uid}\n"
            f"gid={record.gid}\n"
            "stack=[root]\n"
            "while stack:\n"
            " current=stack.pop()\n"
            " with os.scandir(current) as entries:\n"
            "  for entry in entries:\n"
            "   path=entry.path; metadata=os.lstat(path)\n"
            "   if stat.S_ISDIR(metadata.st_mode): stack.append(path)\n"
            "   elif not stat.S_ISREG(metadata.st_mode): raise RuntimeError('workspace entry is invalid')\n"
            "   os.chown(path,uid,gid,follow_symlinks=False)\n"
        )
        result = self._runner.run(
            (
                self._docker,
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--security-opt=no-new-privileges:true",
                "--cap-drop=ALL",
                "--cap-add=CHOWN",
                "--cap-add=DAC_OVERRIDE",
                "--cap-add=FOWNER",
                "--mount",
                f"type=volume,src={self.name(record)},dst=/workspace,volume-nocopy",
                self._scanner_image,
                "python3",
                "-c",
                f"exec({script!r})",
            ),
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ManagedVolumeBackendError(
                "managed Docker volume ownership normalization failed"
            )


class SubprocessDockerCommandRunner:
    """子进程 Docker 命令执行器。"""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> DockerCommandResult:
        """校验命令参数并以子进程执行。"""

        normalized = tuple(argv)
        if (
            not normalized
            or not Path(normalized[0]).is_absolute()
            or Path(normalized[0]).name != "docker"
            or not 0 < timeout <= _HELPER_TIMEOUT_SECONDS
            or not all(
                isinstance(argument, str)
                and argument
                and "\x00" not in argument
                and "\n" not in argument
                and "\r" not in argument
                for argument in normalized
            )
        ):
            raise ManagedVolumeBackendError("managed volume helper command is invalid")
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
            raise ManagedVolumeBackendError(
                "managed volume helper did not complete"
            ) from error
        if (
            len(completed.stdout) > _MAXIMUM_HELPER_OUTPUT_BYTES
            or len(completed.stderr) > _MAXIMUM_HELPER_OUTPUT_BYTES
        ):
            raise ManagedVolumeBackendError("managed volume helper output is invalid")
        try:
            stdout = completed.stdout.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise ManagedVolumeBackendError(
                "managed volume helper output is invalid"
            ) from error
        return DockerCommandResult(
            returncode=completed.returncode,
            stdout=stdout,
            stderr=completed.stderr.decode("utf-8", errors="replace"),
        )


def _secure_directory(path: Path) -> None:
    """创建并加固目录（拒符号链接、0700）。"""

    if path.is_symlink():
        raise ManagedVolumeBackendError("managed volume directory cannot be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise ManagedVolumeBackendError("managed volume directory is invalid")
    os.chmod(path, 0o700, follow_symlinks=False)


def _fsync_directory(path: Path) -> None:
    """fsync 目录项。"""

    descriptor = os.open(path, os.O_RDONLY | _OPEN_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_json(path: Path, payload: Mapping[str, object], *, mode: int) -> None:
    """原子写 JSON 状态文件。"""

    if path.is_symlink():
        raise ManagedVolumeBackendError("managed volume state cannot be a symlink")
    encoded = json.dumps(
        dict(payload),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    if len(encoded) > _MAXIMUM_HELPER_OUTPUT_BYTES:
        raise ManagedVolumeBackendError("managed volume state is too large")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise


def _remove_owned_maintenance_directory(path: Path) -> None:
    """删除自有维护目录（仅普通文件）。"""

    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ManagedVolumeBackendError("managed volume maintenance path is invalid")
    for child in path.iterdir():
        child_metadata = child.lstat()
        if not stat.S_ISREG(child_metadata.st_mode):
            raise ManagedVolumeBackendError(
                "managed volume maintenance entry is invalid"
            )
        child.unlink()
    path.rmdir()
    _fsync_directory(path.parent)


def _remove_owned_image(path: Path) -> None:
    """删除自有镜像文件。"""

    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(metadata.st_mode):
        raise ManagedVolumeBackendError("managed volume image is invalid")
    path.unlink()
    _fsync_directory(path.parent)


def _remove_owned_mount_directory(path: Path) -> None:
    """删除自有空挂载目录。"""

    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ManagedVolumeBackendError("managed volume mount path is invalid")
    if any(path.iterdir()):
        raise ManagedVolumeBackendError("managed volume mount path is not empty")
    path.rmdir()
    _fsync_directory(path.parent)


def _tree_inventory(root: Path, *, maximum_bytes: int, maximum_inodes: int,
                    manifest: bool) -> tuple[ManagedVolumeMeasurement, dict[str, tuple[object, ...]]]:
    """测量唯一 inode，必要时生成文件内容和元数据清单，不跟随链接。"""
    if not root.is_dir() or root.is_symlink():
        raise ManagedVolumeBackendError("managed volume copy root is invalid")
    device = root.stat().st_dev
    total_bytes = physical = 0
    seen: dict[tuple[int, int], str] = {}
    inventory: dict[str, tuple[object, ...]] = {}
    stack = [root]
    while stack:
        path = stack.pop()
        metadata = path.lstat()
        if metadata.st_dev != device:
            raise ManagedVolumeBackendError("managed volume copy crosses a mount boundary")
        relative = path.relative_to(root).as_posix()
        key = (metadata.st_dev, metadata.st_ino)
        first = seen.get(key)
        if first is None:
            seen[key] = relative
            physical += metadata.st_blocks * 512
            if stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                total_bytes += metadata.st_size
        if total_bytes > maximum_bytes or len(seen) > maximum_inodes:
            raise ManagedVolumeBackendError("managed volume copy exceeds target limits")
        metadata_fields = (stat.S_IMODE(metadata.st_mode), metadata.st_uid, metadata.st_gid, metadata.st_mtime_ns)
        if stat.S_ISDIR(metadata.st_mode):
            value = ("directory", *metadata_fields)
            stack.extend(sorted(path.iterdir(), reverse=True))
        elif stat.S_ISLNK(metadata.st_mode):
            value = ("symlink", *metadata_fields, os.readlink(path))
        elif stat.S_ISREG(metadata.st_mode):
            if first is not None:
                value = ("hardlink", *metadata_fields, first)
            elif manifest:
                fd = os.open(path, os.O_RDONLY | _OPEN_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    checked = os.fstat(stream.fileno())
                    if (checked.st_dev, checked.st_ino) != key or not stat.S_ISREG(checked.st_mode):
                        raise ManagedVolumeBackendError("managed volume file changed during verification")
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                value = ("file", *metadata_fields, metadata.st_size, digest)
            else:
                value = ()
        elif not manifest and (stat.S_ISFIFO(metadata.st_mode) or stat.S_ISSOCK(metadata.st_mode)):
            value = ()
        else:
            raise ManagedVolumeBackendError("managed volume copy rejects special entries")
        if manifest:
            inventory[relative] = value
    return ManagedVolumeMeasurement(total_bytes, physical, len(seen)), inventory


def _measure_live_loop_tree(root: Path) -> ManagedVolumeMeasurement:
    """运行中用量测量按固定目录 fd 遍历，拒绝链接替换竞态和跨挂载。"""
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    device = os.fstat(root_fd).st_dev
    seen: set[tuple[int, int]] = set()
    logical = physical = 0

    def visit(meta: os.stat_result) -> bool:
        """访问单个 inode 并累计用量。"""

        nonlocal logical, physical
        if meta.st_dev != device:
            raise ManagedVolumeBackendError("live volume scan crosses a mount boundary")
        identity = (meta.st_dev, meta.st_ino)
        if identity in seen:
            return False
        seen.add(identity)
        if len(seen) > 1_000_000:
            raise ManagedVolumeBackendError("live volume scan exceeds safe inode bound")
        physical += meta.st_blocks * 512
        if stat.S_ISREG(meta.st_mode) or stat.S_ISLNK(meta.st_mode):
            logical += meta.st_size
        elif not (stat.S_ISDIR(meta.st_mode) or stat.S_ISFIFO(meta.st_mode) or stat.S_ISSOCK(meta.st_mode)):
            raise ManagedVolumeBackendError("live volume scan rejects special entries")
        return True

    def directory(fd: int, depth: int) -> None:
        """递归扫描目录（限深、拒链接替换）。"""

        if depth > 64:
            raise ManagedVolumeBackendError("live volume scan exceeds path depth bound")
        with os.scandir(fd) as entries:
            for entry in entries:
                meta = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                if visit(meta) and stat.S_ISDIR(meta.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        actual = os.fstat(child)
                        if (actual.st_dev, actual.st_ino) != (meta.st_dev, meta.st_ino):
                            raise ManagedVolumeBackendError("live volume directory changed during scan")
                        directory(child, depth + 1)
                    finally:
                        os.close(child)

    try:
        visit(os.fstat(root_fd))
        directory(root_fd, 0)
        return ManagedVolumeMeasurement(logical, physical, len(seen))
    except OSError as error:
        raise ManagedVolumeBackendError("live volume scan changed during measurement") from error
    finally:
        os.close(root_fd)


def _copy_managed_tree(
    source: Path,
    target: Path,
    *,
    geometry: ManagedVolumeGeometry,
) -> str:
    """复制托管卷目录树并校验清单一致。"""

    existing = tuple(target.iterdir())
    if existing:
        if (
            len(existing) != 1
            or existing[0].name != "lost+found"
            or existing[0].is_symlink()
            or not existing[0].is_dir()
        ):
            raise ManagedVolumeBackendError("managed volume replacement is not empty")
        shutil.rmtree(existing[0])
    _expected_usage, expected = _tree_inventory(
        source,
        maximum_bytes=geometry.bytes_logical_limit,
        maximum_inodes=geometry.inodes_logical_limit,
        manifest=True,
    )
    links: dict[tuple[int, int], Path] = {}

    def copy_entry(old: Path, new: Path) -> None:
        """递归复制单个条目并保留硬链接。"""

        metadata = old.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            new.mkdir(exist_ok=True)
            for child in sorted(old.iterdir()):
                copy_entry(child, new / child.name)
        elif stat.S_ISLNK(metadata.st_mode):
            new.symlink_to(os.readlink(old))
        elif stat.S_ISREG(metadata.st_mode):
            key = (metadata.st_dev, metadata.st_ino)
            if key in links:
                os.link(links[key], new, follow_symlinks=False)
            else:
                shutil.copyfile(old, new, follow_symlinks=False)
                links[key] = new
        else:
            raise ManagedVolumeBackendError("managed volume copy rejects special entries")
        if (new.lstat().st_uid, new.lstat().st_gid) != (metadata.st_uid, metadata.st_gid):
            os.chown(new, metadata.st_uid, metadata.st_gid, follow_symlinks=False)
        shutil.copystat(old, new, follow_symlinks=False)

    try:
        copy_entry(source, target)
    except (OSError, shutil.Error) as error:
        raise ManagedVolumeBackendError("managed volume copy failed") from error
    _actual_usage, actual = _tree_inventory(
        target,
        maximum_bytes=geometry.bytes_logical_limit,
        maximum_inodes=geometry.inodes_logical_limit,
        manifest=True,
    )
    if actual != expected:
        raise ManagedVolumeBackendError("managed volume copy differs")
    for current, _directories, filenames in os.walk(target, topdown=False):
        current_path = Path(current)
        for name in filenames:
            if (current_path / name).is_symlink():
                continue
            descriptor = os.open(
                current_path / name,
                os.O_RDONLY | _OPEN_NOFOLLOW,
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _fsync_directory(current_path)
    return hashlib.sha256(json.dumps(expected, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode()).hexdigest()


class DockerManagedVolumeHelper:
    """经 Docker 容器运行托管卷助手。"""

    def __init__(
        self,
        *,
        docker_executable: str,
        image_reference: str,
        layout: ManagedVolumeLayout,
        runner: DockerCommandRunner | None = None,
    ) -> None:
        """校验可执行文件、镜像与布局。"""

        docker_path = Path(docker_executable)
        if not docker_path.is_absolute() or docker_path.name != "docker":
            raise ValueError("managed volume docker executable is invalid")
        if _IMAGE_REFERENCE.fullmatch(image_reference) is None:
            raise ValueError("managed volume helper image must use an immutable digest")
        if not isinstance(layout, ManagedVolumeLayout):
            raise TypeError("layout must be ManagedVolumeLayout")
        self._docker = docker_executable
        self._image = image_reference
        self._layout = layout
        self._runner = runner or SubprocessDockerCommandRunner()

    def run(
        self,
        request: ManagedVolumeHelperRequest,
    ) -> ManagedVolumeHelperResult:
        """写入请求、运行助手容器并回收目录。"""

        if not isinstance(request, ManagedVolumeHelperRequest):
            raise TypeError("request must be ManagedVolumeHelperRequest")
        if request.data_root != str(self._layout.data_root):
            raise ManagedVolumeBackendError("managed volume helper root differs")
        directory = self._layout.maintenance_path(request.maintenance_id)
        _secure_directory(self._layout.data_root)
        _secure_directory(self._layout.maintenance_root)
        if directory.exists() or directory.is_symlink():
            raise ManagedVolumeBackendError("managed volume maintenance id is in use")
        directory.mkdir(mode=0o700)
        request_path = directory / "request.json"
        try:
            _atomic_json(request_path, request.to_json(), mode=0o600)
            argv = (
                self._docker,
                "run",
                "--rm",
                f"--name=sm-managed-volume-{request.maintenance_id}",
                "--label=sm.workspace.managed=true",
                f"--label=sm.workspace.maintenance_id={request.maintenance_id}",
                f"--label=sm.workspace.workspace_id={request.workspace_id}",
                "--network",
                "none",
                "--read-only",
                "--security-opt=no-new-privileges:true",
                "--cap-drop=ALL",
                "--cap-add=SYS_ADMIN",
                "--cap-add=MKNOD",
                "--cap-add=CHOWN",
                "--cap-add=FOWNER",
                "--cap-add=DAC_READ_SEARCH",
                "--cap-add=DAC_OVERRIDE",
                "--device=/dev/loop-control:/dev/loop-control:rwm",
                "--device-cgroup-rule=b 7:* rwm",
                "--mount",
                f"type=bind,src={self._layout.data_root},dst={self._layout.data_root}",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,nodev,size=16m",
                self._image,
                "python3",
                "-m",
                "workspace_runtime_agent.volume_helper",
                "--request",
                str(request_path),
            )
            result = self._runner.run(argv, timeout=_HELPER_TIMEOUT_SECONDS)
            if result.returncode != 0:
                raise ManagedVolumeBackendError(
                    f"managed volume {request.action} helper failed"
                )
            try:
                payload = json.loads(result.stdout)
                parsed = ManagedVolumeHelperResult.from_json(payload)
                parsed.require_matches(request)
            except (json.JSONDecodeError, ManagedVolumeContractError) as error:
                raise ManagedVolumeBackendError(
                    "managed volume helper result is invalid"
                ) from error
            return parsed
        finally:
            _remove_owned_maintenance_directory(directory)


class LocalLoopVolumeHelper:
    """在显式受信 Linux Agent 的挂载命名空间执行固定 ext4 操作。"""

    def __init__(self, layout: ManagedVolumeLayout) -> None:
        """保存布局。"""

        self._layout = layout

    def run(self, request: ManagedVolumeHelperRequest) -> ManagedVolumeHelperResult:
        """在本机挂载命名空间执行固定 ext4 操作。"""

        from .volume_helper import (
            ManagedVolumeHelperError, SparseImageAllocator, SubprocessHelperCommandRunner,
            _default_syncfs, execute_helper,
        )
        if request.data_root != str(self._layout.data_root):
            raise ManagedVolumeBackendError("managed loop volume helper root differs")
        try:
            return execute_helper(request, commands=SubprocessHelperCommandRunner(),
                                  allocator=SparseImageAllocator(), syncfs=_default_syncfs)
        except (ManagedVolumeHelperError, OSError) as error:
            raise ManagedVolumeBackendError(str(error)) from error


def verify_loop_backend(*, data_root: Path, daemon_data_root: Path, docker_executable: str,
                        agent_image: str) -> None:
    """用一次独立临时卷核验真实容量、inode 和 Docker 挂载可见性。"""
    if _IMAGE_REFERENCE.fullmatch(agent_image) is None:
        raise ManagedVolumeBackendError("loop quota probe requires an immutable Agent image")
    _secure_directory(data_root)
    with tempfile.TemporaryDirectory(prefix="quota-probe-", dir=data_root) as temporary:
        layout = ManagedVolumeLayout.from_data_root(Path(temporary))
        backend = PortableManagedVolumeBackend(layout=layout, helper=LocalLoopVolumeHelper(layout))
        workspace_id = str(uuid4())
        attached = backend.attach(geometry=ManagedVolumeGeometry(32 * 1024**2, 2048),
                                  workspace_id=workspace_id, uid=0, gid=0, writer_epoch=1)
        try:
            marker = "tenon-loop-quota-probe"
            (attached.mount_path / "probe.txt").write_text(marker, encoding="utf-8")
            filesystem = os.statvfs(attached.mount_path)
            if filesystem.f_blocks * filesystem.f_frsize > 32 * 1024**2 or filesystem.f_files != 2048:
                raise ManagedVolumeBackendError("loop quota geometry probe differs")
            daemon_path = daemon_data_root / attached.mount_path.relative_to(data_root)
            if "," in str(daemon_path) or any(ch.isspace() for ch in str(daemon_path)):
                raise ManagedVolumeBackendError("loop quota probe path is invalid")
            result = SubprocessDockerCommandRunner().run((docker_executable, "run", "--rm", "--pull=never",
                "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                "--mount", f"type=bind,src={daemon_path},dst=/probe,readonly", agent_image,
                "python3", "-I", "-c", "from pathlib import Path; print(Path('/probe/probe.txt').read_text())"),
                timeout=30)
            if result.returncode or result.stdout.strip() != marker:
                raise ManagedVolumeBackendError("loop quota mount is not visible to Docker daemon")
            measured = backend.usage(workspace_id)
            if measured.logical_bytes_used < len(marker) or measured.inodes_used < 2:
                raise ManagedVolumeBackendError("loop quota usage probe differs")
            try:
                with (attached.mount_path / "quota-probe.bin").open("wb") as file:
                    for _ in range(40):
                        file.write(b"x" * 1024**2)
                        file.flush()
                        os.fsync(file.fileno())
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise ManagedVolumeBackendError("loop quota write probe failed") from error
            else:
                raise ManagedVolumeBackendError("loop quota did not enforce ENOSPC")
        finally:
            backend.detach(workspace_id, writer_epoch=1)
            backend.delete_volume(workspace_id, expected_volume_id=attached.volume_id)


@dataclass(frozen=True, slots=True)
class ManagedVolumeAttachment:
    """卷挂载结果。"""

    workspace_id: str
    volume_id: str
    mount_path: Path
    loop_device: str
    writer_epoch: int
    docker_volume_name: str = ""


@dataclass(frozen=True, slots=True)
class ManagedVolumeReconcileResult:
    """对账结果：已释放与已校验的写入者。"""

    released_writer_workspace_ids: tuple[str, ...]
    verified_writer_workspace_ids: tuple[str, ...]


class PortableManagedVolumeBackend:
    """可移植托管卷后端：命名卷或 loop 卷的记录与编排。"""

    def __init__(
        self,
        *,
        layout: ManagedVolumeLayout,
        helper: ManagedVolumeHelper | None = None,
        docker_volume_manager: DockerNamedVolumeManager | None = None,
        clock: Callable[[], int] = lambda: int(time.time()),
        uuid_factory: Callable[[], UUID] = uuid4,
    ) -> None:
        """校验依赖并加固布局目录。"""

        if not isinstance(layout, ManagedVolumeLayout):
            raise TypeError("layout must be ManagedVolumeLayout")
        if not callable(clock) or not callable(uuid_factory):
            raise TypeError("managed volume backend dependency is invalid")
        self._layout = layout
        self._helper = helper
        self._docker_volume_manager = docker_volume_manager
        self._clock = clock
        self._uuid_factory = uuid_factory
        for directory in (
            layout.data_root,
            layout.image_root,
            layout.mount_root,
            layout.state_root,
            layout.control_root,
            layout.maintenance_root,
        ):
            _secure_directory(directory)

    @contextmanager
    def _lock(self, workspace_id: str, *, create: bool = True) -> Iterator[None]:
        """工作区级文件锁上下文。"""

        state_directory = self._layout.state_path(workspace_id)
        if create:
            _secure_directory(state_directory)
        elif (
            state_directory.is_symlink()
            or not state_directory.is_dir()
        ):
            raise ManagedVolumeBackendError("managed volume state is unavailable")
        lock_path = state_directory / "operation.lock"
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | _OPEN_NOFOLLOW,
            0o600,
        )
        try:
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _record_path(self, workspace_id: str) -> Path:
        """返回卷记录文件路径。"""

        return self._layout.state_path(workspace_id) / "volume.json"

    def _replacement_path(self, workspace_id: str) -> Path:
        """返回替换日志文件路径。"""

        return self._layout.state_path(workspace_id) / "replacement.json"

    def _usage_path(self, workspace_id: str) -> Path:
        """返回用量文件路径。"""

        return self._layout.state_path(workspace_id) / "usage.json"

    def _read_usage_unlocked(self, workspace_id: str) -> ManagedVolumeUsage | None:
        """读取用量记录并校验属主。"""

        path = self._usage_path(workspace_id)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 64 * 1024:
            raise ManagedVolumeBackendError("managed volume usage state is invalid")
        try:
            usage = ManagedVolumeUsage.from_json(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ManagedVolumeBackendError(
                "managed volume usage state is invalid"
            ) from error
        if usage.workspace_id != workspace_id:
            raise ManagedVolumeBackendError("managed volume usage owner differs")
        return usage

    def _write_usage_unlocked(self, usage: ManagedVolumeUsage) -> ManagedVolumeUsage:
        """校验并原子写用量记录。"""

        validated = ManagedVolumeUsage.from_json(usage.to_json())
        _atomic_json(
            self._usage_path(validated.workspace_id),
            validated.to_json(),
            mode=0o600,
        )
        return validated

    def _read_record_unlocked(self, workspace_id: str) -> ManagedVolumeRecord | None:
        """读取卷记录。"""

        path = self._record_path(workspace_id)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 64 * 1024:
            raise ManagedVolumeBackendError("managed volume state is invalid")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return ManagedVolumeRecord.from_json(payload)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ManagedVolumeContractError) as error:
            raise ManagedVolumeBackendError("managed volume state is invalid") from error

    def _read_replacement_journal(
        self,
        workspace_id: str,
    ) -> tuple[str, str, ManagedVolumeRecord, ManagedVolumeRecord] | None:
        """读取并校验替换日志。"""

        path = self._replacement_path(workspace_id)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 128 * 1024:
            raise ManagedVolumeBackendError(
                "managed volume replacement journal is invalid"
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or set(payload) != {
                "schema_version",
                "operation_id",
                "stage",
                "original",
                "target",
            }:
                raise ManagedVolumeContractError("replacement fields differ")
            if payload["schema_version"] != 1:
                raise ManagedVolumeContractError("replacement schema differs")
            operation_id = str(UUID(str(payload["operation_id"])))
            if operation_id != payload["operation_id"]:
                raise ManagedVolumeContractError("replacement operation differs")
            stage = payload["stage"]
            if stage not in {
                "allocating",
                "formatted",
                "copied",
                "mounted",
                "swapping",
                "swapped",
                "attach_uncertain",
                "detach_uncertain",
                "source_attach_uncertain",
                "target_attach_uncertain",
                "copy_or_detach_uncertain",
            }:
                raise ManagedVolumeContractError("replacement stage differs")
            original = ManagedVolumeRecord.from_json(payload["original"])
            target = ManagedVolumeRecord.from_json(payload["target"])
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ManagedVolumeContractError,
            TypeError,
            ValueError,
            AttributeError,
        ) as error:
            raise ManagedVolumeBackendError(
                "managed volume replacement journal is invalid"
            ) from error
        expected_target_workspace = (
            workspace_id if self._docker_volume_manager is not None else operation_id
        )
        if (
            original.workspace_id != workspace_id
            or target.workspace_id != expected_target_workspace
            or original.volume_id == target.volume_id
        ):
            raise ManagedVolumeBackendError(
                "managed volume replacement journal identity differs"
            )
        return operation_id, str(stage), original, target

    def _reconcile_replacement_unlocked(
        self,
        record: ManagedVolumeRecord,
    ) -> ManagedVolumeRecord:
        """对账替换日志：完成或回滚迁移。"""

        journal = self._read_replacement_journal(record.workspace_id)
        if journal is None:
            return record
        operation_id, stage, original, target = journal
        if self._docker_volume_manager is not None:
            return self._reconcile_named_replacement_unlocked(
                record,
                stage=stage,
                original=original,
                target=target,
            )
        if record.volume_id == target.volume_id and stage in {"swapping", "swapped"}:
            _remove_owned_image(self._layout.image_path(original.volume_id))
            _remove_owned_mount_directory(self._layout.mount_path(operation_id))
            path = self._replacement_path(record.workspace_id)
            path.unlink()
            _fsync_directory(path.parent)
            if record.state != "formatted":
                record = self._write_record(
                    replace(record, state="formatted", writer_epoch=0, loop_device="")
                )
            return record
        if record.volume_id != original.volume_id:
            raise ManagedVolumeBackendError(
                "managed volume replacement journal authority differs"
            )
        try:
            self._inspect_and_detach_unrecorded(target, read_only=False)
            self._inspect_and_detach_unrecorded(original, read_only=True)
            _remove_owned_mount_directory(self._layout.mount_path(operation_id))
            _remove_owned_image(self._layout.image_path(target.volume_id))
        except ManagedVolumeBackendError:
            if record.state != "quarantined":
                record = self._write_record(
                    replace(record, state="quarantined", writer_epoch=0)
                )
            return record
        path = self._replacement_path(record.workspace_id)
        path.unlink()
        _fsync_directory(path.parent)
        return self._write_record(
            replace(
                original,
                state="formatted",
                writer_epoch=0,
                loop_device="",
                read_only=False,
            )
        )

    def _reconcile_named_replacement_unlocked(
        self,
        record: ManagedVolumeRecord,
        *,
        stage: str,
        original: ManagedVolumeRecord,
        target: ManagedVolumeRecord,
    ) -> ManagedVolumeRecord:
        """对账命名卷替换日志。"""

        if self._docker_volume_manager is None:
            raise AssertionError("Docker named volume manager is unavailable")
        journal_path = self._replacement_path(record.workspace_id)
        if record.volume_id == target.volume_id:
            if stage not in {"swapping", "swapped"}:
                raise ManagedVolumeBackendError(
                    "managed volume replacement journal authority differs"
                )
            try:
                self._docker_volume_manager.verify(target)
                self._docker_volume_manager.remove_if_present(original)
            except ManagedVolumeBackendError:
                return self._write_record(
                    replace(record, state="quarantined", writer_epoch=0)
                )
            journal_path.unlink()
            _fsync_directory(journal_path.parent)
            if record.state != "formatted":
                return self._write_record(
                    replace(record, state="formatted", writer_epoch=0, loop_device="")
                )
            return record
        if record.volume_id != original.volume_id:
            raise ManagedVolumeBackendError(
                "managed volume replacement journal authority differs"
            )
        if stage not in {"allocating", "formatted", "copied", "swapping"}:
            raise ManagedVolumeBackendError(
                "managed volume replacement journal authority differs"
            )
        try:
            self._docker_volume_manager.verify(original)
            self._docker_volume_manager.remove_if_present(target)
        except ManagedVolumeBackendError:
            return self._write_record(
                replace(record, state="quarantined", writer_epoch=0)
            )
        journal_path.unlink()
        _fsync_directory(journal_path.parent)
        return self._write_record(
            replace(original, state="formatted", writer_epoch=0, loop_device="")
        )

    def _inspect_and_detach_unrecorded(
        self,
        record: ManagedVolumeRecord,
        *,
        read_only: bool,
    ) -> None:
        """检查未记录卷并卸载。"""

        result = self._run_helper(
            "inspect",
            record,
            read_only=read_only,
        )
        if result.state == "detached":
            return
        mounted = replace(
            record,
            state="mounted",
            writer_epoch=0,
            loop_device=result.loop_device,
            read_only=read_only,
        )
        self._run_helper(
            "detach",
            mounted,
            read_only=read_only,
        )

    def read_record(self, workspace_id: str) -> ManagedVolumeRecord | None:
        """加锁读取卷记录。"""

        state_directory = self._layout.state_path(workspace_id)
        if not state_directory.exists():
            return None
        with self._lock(workspace_id, create=False):
            return self._read_record_unlocked(workspace_id)

    def _write_record(self, record: ManagedVolumeRecord) -> ManagedVolumeRecord:
        """原子写卷记录。"""

        normalized = replace(record, updated_at=int(self._clock()))
        validated = ManagedVolumeRecord.from_json(normalized.to_json())
        _atomic_json(
            self._record_path(validated.workspace_id),
            validated.to_json(),
            mode=0o600,
        )
        return validated

    def _new_request(
        self,
        action: str,
        record: ManagedVolumeRecord,
        *,
        maintenance_id: str | None = None,
        read_only: bool = False,
    ) -> ManagedVolumeHelperRequest:
        """构造助手请求。"""

        return ManagedVolumeHelperRequest.from_json(
            {
                "schema_version": MANAGED_VOLUME_SCHEMA_VERSION,
                "action": action,
                "maintenance_id": maintenance_id or str(self._uuid_factory()),
                "data_root": str(self._layout.data_root),
                "workspace_id": record.workspace_id,
                "volume_id": record.volume_id,
                "image_path": str(self._layout.image_path(record.volume_id)),
                "mount_path": str(self._layout.mount_path(record.workspace_id)),
                "bytes_logical_limit": record.bytes_logical_limit,
                "inodes_logical_limit": record.inodes_logical_limit,
                "uid": record.uid,
                "gid": record.gid,
                "loop_device": record.loop_device,
                "read_only": read_only,
            }
        )

    def _run_helper(
        self,
        action: str,
        record: ManagedVolumeRecord,
        *,
        maintenance_id: str | None = None,
        read_only: bool = False,
    ) -> ManagedVolumeHelperResult:
        """运行助手并校验结果匹配。"""

        if self._helper is None:
            raise ManagedVolumeBackendError("managed volume helper is unavailable")
        try:
            request = self._new_request(
                action,
                record,
                maintenance_id=maintenance_id,
                read_only=read_only,
            )
            result = self._helper.run(request)
            result.require_matches(request)
            return result
        except Exception as error:
            raise ManagedVolumeBackendError(
                f"managed volume {action} failed"
            ) from error

    def _to_attachment(self, record: ManagedVolumeRecord) -> ManagedVolumeAttachment:
        """投影卷记录为挂载结果。"""

        return ManagedVolumeAttachment(
            workspace_id=record.workspace_id,
            volume_id=record.volume_id,
            mount_path=self._layout.mount_path(record.workspace_id),
            loop_device=record.loop_device,
            writer_epoch=record.writer_epoch,
            docker_volume_name=(
                self._docker_volume_manager.name(record)
                if self._docker_volume_manager is not None else ""
            ),
        )

    def _resize_unlocked(
        self,
        original: ManagedVolumeRecord,
        geometry: ManagedVolumeGeometry,
    ) -> ManagedVolumeRecord:
        """通过替换卷迁移实现容量变更。"""

        if self._docker_volume_manager is not None:
            return self._write_record(
                replace(
                    original,
                    bytes_logical_limit=geometry.bytes_logical_limit,
                    inodes_logical_limit=geometry.inodes_logical_limit,
                )
            )
        operation_id = str(self._uuid_factory())
        target_volume_id = str(self._uuid_factory())
        target = ManagedVolumeRecord.from_json(
            {
                **original.to_json(),
                "workspace_id": operation_id,
                "volume_id": target_volume_id,
                "image_name": f"{target_volume_id}.img",
                "mount_name": operation_id,
                "bytes_logical_limit": geometry.bytes_logical_limit,
                "inodes_logical_limit": geometry.inodes_logical_limit,
                "writer_epoch": 0,
                "loop_device": "",
                "state": "allocating",
                "updated_at": int(self._clock()),
            }
        )
        replacement_path = self._replacement_path(original.workspace_id)
        if replacement_path.exists() or replacement_path.is_symlink():
            raise ManagedVolumeBackendError(
                "managed volume replacement is already pending"
            )
        migrating = self._write_record(replace(original, state="migrating"))

        def write_journal(stage: str) -> None:
            """原子写替换日志。"""

            _atomic_json(
                replacement_path,
                {
                    "schema_version": 1,
                    "operation_id": operation_id,
                    "stage": stage,
                    "original": original.to_json(),
                    "target": target.to_json(),
                },
                mode=0o600,
            )

        def remove_journal() -> None:
            """删除替换日志。"""

            replacement_path.unlink(missing_ok=True)
            _fsync_directory(replacement_path.parent)

        write_journal("allocating")
        try:
            self._run_helper(
                "create",
                target,
                maintenance_id=operation_id,
            )
        except ManagedVolumeBackendError:
            self._write_record(replace(original, state="formatted"))
            remove_journal()
            raise
        target = replace(target, state="formatted")
        write_journal("formatted")
        source_attaching = replace(original, state="attached")
        try:
            source_result = self._run_helper(
                "attach",
                source_attaching,
                maintenance_id=operation_id,
                read_only=True,
            )
        except ManagedVolumeBackendError:
            self._write_record(replace(migrating, state="quarantined"))
            write_journal("source_attach_uncertain")
            raise
        source_mounted = replace(
            source_attaching,
            state="mounted",
            loop_device=source_result.loop_device,
        )
        target_attaching = replace(target, state="attached")
        try:
            target_result = self._run_helper(
                "attach",
                target_attaching,
                maintenance_id=operation_id,
            )
        except ManagedVolumeBackendError as attach_error:
            try:
                self._run_helper(
                    "detach",
                    source_mounted,
                    maintenance_id=operation_id,
                    read_only=True,
                )
            except ManagedVolumeBackendError as cleanup_error:
                attach_error.add_note(
                    f"Source detach also failed: {type(cleanup_error).__name__}"
                )
            self._write_record(replace(migrating, state="quarantined"))
            write_journal("target_attach_uncertain")
            raise
        target_mounted = replace(
            target_attaching,
            state="mounted",
            loop_device=target_result.loop_device,
        )
        copy_error: ManagedVolumeBackendError | None = None
        try:
            _copy_managed_tree(
                self._layout.mount_path(original.workspace_id),
                self._layout.mount_path(operation_id),
                geometry=geometry,
            )
        except (ManagedVolumeBackendError, OSError) as error:
            copy_error = error if isinstance(error, ManagedVolumeBackendError) else ManagedVolumeBackendError("managed volume copy failed")
        detach_error: ManagedVolumeBackendError | None = None
        try:
            self._run_helper(
                "detach",
                target_mounted,
                maintenance_id=operation_id,
            )
        except ManagedVolumeBackendError as error:
            detach_error = error
        try:
            self._run_helper(
                "detach",
                source_mounted,
                maintenance_id=operation_id,
                read_only=True,
            )
        except ManagedVolumeBackendError as error:
            if detach_error is None:
                detach_error = error
            else:
                detach_error.add_note(
                    f"Source detach also failed: {type(error).__name__}"
                )
        if detach_error is not None:
            self._write_record(replace(migrating, state="quarantined"))
            write_journal("copy_or_detach_uncertain")
            if copy_error is not None:
                detach_error.add_note(
                    f"Volume copy also failed: {type(copy_error).__name__}"
                )
            raise detach_error
        _remove_owned_mount_directory(self._layout.mount_path(operation_id))
        if copy_error is not None:
            _remove_owned_image(self._layout.image_path(target.volume_id))
            self._write_record(replace(original, state="formatted"))
            remove_journal()
            raise copy_error
        authoritative_target = ManagedVolumeRecord.from_json(
            {
                **target.to_json(),
                "workspace_id": original.workspace_id,
                "mount_name": original.workspace_id,
                "state": "formatted",
                "loop_device": "",
            }
        )
        write_journal("swapping")
        self._write_record(authoritative_target)
        write_journal("swapped")
        _remove_owned_image(self._layout.image_path(original.volume_id))
        remove_journal()
        return authoritative_target

    def attach(
        self,
        *,
        geometry: ManagedVolumeGeometry,
        workspace_id: str,
        uid: int,
        gid: int,
        writer_epoch: int,
    ) -> ManagedVolumeAttachment:
        """挂载卷：创建、迁移、恢复与写入者接管。"""

        if not isinstance(geometry, ManagedVolumeGeometry):
            raise TypeError("geometry must be ManagedVolumeGeometry")
        if isinstance(writer_epoch, bool) or not isinstance(writer_epoch, int) or writer_epoch < 1:
            raise ManagedVolumeBackendError("managed volume writer epoch is invalid")
        with self._lock(workspace_id):
            record = self._read_record_unlocked(workspace_id)
            if record is None:
                volume_id = str(self._uuid_factory())
                record = ManagedVolumeRecord.from_json(
                    {
                        "schema_version": MANAGED_VOLUME_SCHEMA_VERSION,
                        "format_version": MANAGED_VOLUME_FORMAT_VERSION,
                        "workspace_id": workspace_id,
                        "volume_id": volume_id,
                        "image_name": f"{volume_id}.img",
                        "mount_name": workspace_id,
                        "bytes_logical_limit": geometry.bytes_logical_limit,
                        "inodes_logical_limit": geometry.inodes_logical_limit,
                        "uid": uid,
                        "gid": gid,
                        "writer_epoch": 0,
                        "loop_device": "",
                        "read_only": False,
                        "state": "allocating",
                        "updated_at": int(self._clock()),
                    }
                )
                record = self._write_record(record)
                try:
                    if self._docker_volume_manager is not None:
                        self._docker_volume_manager.ensure(record)
                    else:
                        self._run_helper("create", record)
                except ManagedVolumeBackendError:
                    self._write_record(replace(record, state="quarantined"))
                    raise
                record = self._write_record(replace(record, state="formatted"))
            if record.uid != uid or record.gid != gid:
                raise ManagedVolumeBackendError("managed volume geometry differs")
            if record.geometry != geometry:
                if record.state != "formatted":
                    raise ManagedVolumeBackendError(
                        "managed volume geometry cannot change with an active writer"
                    )
                record = self._resize_unlocked(record, geometry)
            if record.state == "quarantined":
                raise ManagedVolumeBackendError("managed volume is quarantined")
            if record.state == "ready":
                if writer_epoch < record.writer_epoch:
                    raise ManagedVolumeBackendError("managed volume writer is stale")
                if writer_epoch == record.writer_epoch:
                    try:
                        if self._docker_volume_manager is not None:
                            self._docker_volume_manager.verify(record)
                        else:
                            self._run_helper("verify", record)
                    except ManagedVolumeBackendError:
                        self._write_record(
                            replace(record, state="quarantined", writer_epoch=0)
                        )
                        raise
                    return self._to_attachment(record)
                record = self._detach_unlocked(record)
            elif record.writer_epoch > writer_epoch:
                raise ManagedVolumeBackendError("managed volume writer is stale")
            attaching = self._write_record(
                replace(record, state="attached", writer_epoch=0, loop_device="")
            )
            try:
                if self._docker_volume_manager is not None:
                    self._docker_volume_manager.verify(attaching)
                    result = None
                else:
                    result = self._run_helper("attach", attaching)
            except ManagedVolumeBackendError:
                self._write_record(
                    replace(attaching, state="quarantined", writer_epoch=0)
                )
                raise
            mounted = self._write_record(
                replace(
                    attaching,
                    state="mounted",
                    writer_epoch=0,
                    loop_device="" if result is None else result.loop_device,
                )
            )
            ready = self._write_record(
                replace(
                    mounted,
                    state="ready",
                    writer_epoch=writer_epoch,
                )
            )
            return self._to_attachment(ready)

    def _detach_unlocked(
        self,
        record: ManagedVolumeRecord,
        *,
        maintenance_id: str | None = None,
        read_only: bool = False,
    ) -> ManagedVolumeRecord:
        """卸载卷并回到 formatted。"""

        if record.state not in {"ready", "mounted"}:
            return record
        detaching = self._write_record(replace(record, state="detaching"))
        try:
            if self._docker_volume_manager is not None:
                self._docker_volume_manager.verify(detaching)
            else:
                self._run_helper(
                    "detach", detaching, maintenance_id=maintenance_id,
                    read_only=read_only,
                )
        except ManagedVolumeBackendError:
            self._write_record(
                replace(detaching, state="quarantined", writer_epoch=0)
            )
            raise
        return self._write_record(
            replace(
                detaching,
                state="formatted",
                writer_epoch=0,
                loop_device="",
                read_only=False,
            )
        )

    def _recover_transient_unlocked(
        self,
        record: ManagedVolumeRecord,
    ) -> ManagedVolumeRecord:
        """恢复瞬态：检查、卸载或转隔离。"""

        if self._docker_volume_manager is not None:
            try:
                if record.state == "allocating":
                    self._docker_volume_manager.ensure(record)
                else:
                    self._docker_volume_manager.verify(record)
            except ManagedVolumeBackendError:
                return self._write_record(
                    replace(record, state="quarantined", writer_epoch=0)
                )
            return self._write_record(
                replace(
                    record,
                    state="formatted",
                    writer_epoch=0,
                    loop_device="",
                    read_only=False,
                )
            )
        try:
            result = self._run_helper(
                "inspect",
                record,
                read_only=record.read_only,
            )
        except ManagedVolumeBackendError:
            return self._write_record(
                replace(record, state="quarantined", writer_epoch=0)
            )
        if result.state == "detached":
            return self._write_record(
                replace(
                    record,
                    state="formatted",
                    writer_epoch=0,
                    loop_device="",
                    read_only=False,
                )
            )
        mounted = self._write_record(
            replace(
                record,
                state="mounted",
                writer_epoch=0,
                loop_device=result.loop_device,
            )
        )
        return self._detach_unlocked(
            mounted,
            read_only=mounted.read_only,
        )

    def _recover_formatted_unlocked(self, record: ManagedVolumeRecord) -> bool:
        """恢复 formatted 态残留挂载。"""

        if self._docker_volume_manager is not None:
            try:
                self._docker_volume_manager.verify(record)
            except ManagedVolumeBackendError:
                self._write_record(
                    replace(record, state="quarantined", writer_epoch=0)
                )
            return False
        try:
            result = self._run_helper("inspect", record)
        except ManagedVolumeBackendError:
            self._write_record(
                replace(record, state="quarantined", writer_epoch=0)
            )
            return False
        if result.state == "detached":
            return False
        mounted = self._write_record(
            replace(
                record,
                state="mounted",
                writer_epoch=0,
                loop_device=result.loop_device,
                read_only=False,
            )
        )
        self._detach_unlocked(mounted)
        return True

    @contextmanager
    def maintenance_mount(
        self,
        workspace_id: str,
        operation_id: str,
        *,
        read_only: bool = False,
    ) -> Iterator[ManagedVolumeAttachment]:
        """维护挂载上下文：附加/卸载维护卷。"""

        if self._docker_volume_manager is not None:
            raise ManagedVolumeBackendError(
                "managed Docker volume maintenance executor is unavailable"
            )
        try:
            normalized_operation_id = str(UUID(operation_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ManagedVolumeBackendError(
                "managed volume maintenance operation is invalid"
            ) from error
        if normalized_operation_id != operation_id or not isinstance(read_only, bool):
            raise ManagedVolumeBackendError(
                "managed volume maintenance operation is invalid"
            )
        state_directory = self._layout.state_path(workspace_id)
        if not state_directory.exists():
            raise ManagedVolumeBackendError("managed volume is unavailable")
        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if record is None:
                raise ManagedVolumeBackendError("managed volume is unavailable")
            if record.state == "ready":
                raise ManagedVolumeBackendError(
                    "managed volume writer must be absent for maintenance"
                )
            if record.state != "formatted":
                raise ManagedVolumeBackendError(
                    "managed volume is unavailable for maintenance"
                )
            attaching = self._write_record(
                replace(record, state="attached", writer_epoch=0, loop_device="")
            )
            try:
                result = self._run_helper(
                    "attach",
                    attaching,
                    maintenance_id=normalized_operation_id,
                    read_only=read_only,
                )
            except ManagedVolumeBackendError:
                self._write_record(replace(attaching, state="quarantined"))
                raise
            mounted = self._write_record(
                replace(
                    attaching,
                    state="mounted",
                    writer_epoch=0,
                    loop_device=result.loop_device,
                    read_only=read_only,
                )
            )
            try:
                yield self._to_attachment(mounted)
            finally:
                self._detach_unlocked(
                    mounted,
                    maintenance_id=normalized_operation_id,
                    read_only=read_only,
                )

    @contextmanager
    def replacement_mount(
        self,
        workspace_id: str,
        operation_id: str,
        *,
        geometry: ManagedVolumeGeometry | None = None,
    ) -> Iterator[ManagedVolumeAttachment]:
        """替换挂载上下文：journal 驱动的阶段化迁移。"""

        if self._docker_volume_manager is not None:
            raise ManagedVolumeBackendError(
                "managed Docker volume maintenance executor is unavailable"
            )
        try:
            normalized_operation_id = str(UUID(operation_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ManagedVolumeBackendError(
                "managed volume replacement operation is invalid"
            ) from error
        if normalized_operation_id != operation_id:
            raise ManagedVolumeBackendError(
                "managed volume replacement operation is invalid"
            )
        state_directory = self._layout.state_path(workspace_id)
        if not state_directory.exists():
            raise ManagedVolumeBackendError("managed volume is unavailable")
        with self._lock(workspace_id, create=False):
            original = self._read_record_unlocked(workspace_id)
            if original is None:
                raise ManagedVolumeBackendError("managed volume is unavailable")
            if original.state == "ready":
                raise ManagedVolumeBackendError(
                    "managed volume writer must be absent for replacement"
                )
            if original.state != "formatted":
                raise ManagedVolumeBackendError(
                    "managed volume is unavailable for replacement"
                )
            target_geometry = geometry or original.geometry
            if not isinstance(target_geometry, ManagedVolumeGeometry):
                raise TypeError("geometry must be ManagedVolumeGeometry")
            target_volume_id = str(self._uuid_factory())
            target = ManagedVolumeRecord.from_json(
                {
                    **original.to_json(),
                    "workspace_id": normalized_operation_id,
                    "volume_id": target_volume_id,
                    "image_name": f"{target_volume_id}.img",
                    "mount_name": normalized_operation_id,
                    "bytes_logical_limit": target_geometry.bytes_logical_limit,
                    "inodes_logical_limit": target_geometry.inodes_logical_limit,
                    "writer_epoch": 0,
                    "loop_device": "",
                    "state": "allocating",
                    "updated_at": int(self._clock()),
                }
            )
            replacement_path = self._replacement_path(workspace_id)
            if replacement_path.exists() or replacement_path.is_symlink():
                raise ManagedVolumeBackendError(
                    "managed volume replacement is already pending"
                )
            migrating = self._write_record(replace(original, state="migrating"))

            def write_journal(stage: str) -> None:
                """原子写替换日志。"""

                _atomic_json(
                    replacement_path,
                    {
                        "schema_version": 1,
                        "operation_id": normalized_operation_id,
                        "stage": stage,
                        "original": original.to_json(),
                        "target": target.to_json(),
                    },
                    mode=0o600,
                )

            def remove_journal() -> None:
                """删除替换日志。"""

                replacement_path.unlink(missing_ok=True)
                _fsync_directory(replacement_path.parent)

            write_journal("allocating")
            try:
                self._run_helper(
                    "create",
                    target,
                    maintenance_id=normalized_operation_id,
                )
            except ManagedVolumeBackendError:
                self._write_record(replace(original, state="formatted"))
                remove_journal()
                raise
            target = replace(target, state="formatted")
            write_journal("formatted")
            attaching = replace(target, state="attached")
            try:
                result = self._run_helper(
                    "attach",
                    attaching,
                    maintenance_id=normalized_operation_id,
                )
            except ManagedVolumeBackendError:
                self._write_record(replace(migrating, state="quarantined"))
                write_journal("attach_uncertain")
                raise
            mounted = replace(
                attaching,
                state="mounted",
                loop_device=result.loop_device,
            )
            write_journal("mounted")
            body_error: BaseException | None = None
            try:
                yield ManagedVolumeAttachment(
                    workspace_id=original.workspace_id,
                    volume_id=mounted.volume_id,
                    mount_path=self._layout.mount_path(normalized_operation_id),
                    loop_device=mounted.loop_device,
                    writer_epoch=0,
                )
            except BaseException as error:
                body_error = error
            try:
                self._run_helper(
                    "detach",
                    mounted,
                    maintenance_id=normalized_operation_id,
                )
            except ManagedVolumeBackendError as detach_error:
                self._write_record(replace(migrating, state="quarantined"))
                write_journal("detach_uncertain")
                if body_error is not None:
                    detach_error.add_note(
                        f"Replacement body also failed: {type(body_error).__name__}"
                    )
                raise
            target = replace(target, state="formatted", loop_device="")
            _remove_owned_mount_directory(
                self._layout.mount_path(normalized_operation_id)
            )
            if body_error is not None:
                _remove_owned_image(self._layout.image_path(target.volume_id))
                self._write_record(replace(original, state="formatted"))
                remove_journal()
                raise body_error
            write_journal("swapping")
            authoritative_target = ManagedVolumeRecord.from_json(
                {
                    **target.to_json(),
                    "workspace_id": original.workspace_id,
                    "mount_name": original.workspace_id,
                }
            )
            self._write_record(authoritative_target)
            write_journal("swapped")
            _remove_owned_image(self._layout.image_path(original.volume_id))
            remove_journal()

    def detach(self, workspace_id: str, *, writer_epoch: int) -> None:
        """按写入者 epoch 卸载卷。"""

        with self._lock(workspace_id):
            record = self._read_record_unlocked(workspace_id)
            if record is None:
                return
            if record.state != "ready":
                return
            if record.writer_epoch > writer_epoch:
                raise ManagedVolumeBackendError(
                    "managed volume has a newer writer"
                )
            if record.writer_epoch < writer_epoch:
                raise ManagedVolumeBackendError("managed volume writer differs")
            self._detach_unlocked(record)

    def current_writer(self, workspace_id: str) -> ManagedVolumeAttachment | None:
        """返回当前活动写入者。"""

        record = self.read_record(workspace_id)
        if record is None or record.state != "ready":
            return None
        return self._to_attachment(record)

    @property
    def uses_docker_named_volumes(self) -> bool:
        """是否使用 Docker 命名卷。"""

        return self._docker_volume_manager is not None

    def export_to_directory(
        self,
        workspace_id: str,
        *,
        operation_id: str,
        target: Path,
    ) -> None:
        """导出命名卷到目录。"""

        if self._docker_volume_manager is None:
            raise ManagedVolumeBackendError("managed Docker volume export is unavailable")
        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if record is None or record.state != "formatted":
                raise ManagedVolumeBackendError(
                    "managed volume is unavailable for export"
                )
            self._docker_volume_manager.export_to_directory(
                record,
                operation_id=operation_id,
                target=target,
            )

    def replace_from_directory(
        self,
        workspace_id: str,
        *,
        operation_id: str,
        source: Path,
    ) -> ManagedVolumeRecord:
        """从目录替换命名卷。"""

        if self._docker_volume_manager is None:
            raise ManagedVolumeBackendError("managed Docker volume replacement is unavailable")
        try:
            normalized_operation_id = str(UUID(operation_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ManagedVolumeBackendError(
                "managed volume replacement operation is invalid"
            ) from error
        if (
            normalized_operation_id != operation_id
            or not source.is_absolute()
            or source.is_symlink()
            or not source.is_dir()
        ):
            raise ManagedVolumeBackendError("managed volume replacement source is invalid")
        with self._lock(workspace_id, create=False):
            original = self._read_record_unlocked(workspace_id)
            if original is None or original.state != "formatted":
                raise ManagedVolumeBackendError(
                    "managed volume is unavailable for replacement"
                )
            replacement_path = self._replacement_path(workspace_id)
            if replacement_path.exists() or replacement_path.is_symlink():
                raise ManagedVolumeBackendError(
                    "managed volume replacement is already pending"
                )
            target_volume_id = str(self._uuid_factory())
            target = ManagedVolumeRecord.from_json(
                {
                    **original.to_json(),
                    "volume_id": target_volume_id,
                    "image_name": f"{target_volume_id}.img",
                    "mount_name": original.workspace_id,
                    "writer_epoch": 0,
                    "loop_device": "",
                    "state": "allocating",
                    "updated_at": int(self._clock()),
                }
            )

            def write_journal(stage: str) -> None:
                """原子写替换日志。"""

                _atomic_json(
                    replacement_path,
                    {
                        "schema_version": 1,
                        "operation_id": normalized_operation_id,
                        "stage": stage,
                        "original": original.to_json(),
                        "target": target.to_json(),
                    },
                    mode=0o600,
                )

            def remove_journal() -> None:
                """删除替换日志。"""

                replacement_path.unlink(missing_ok=True)
                _fsync_directory(replacement_path.parent)

            migrating = self._write_record(replace(original, state="migrating"))
            write_journal("allocating")
            target_created = False
            try:
                self._docker_volume_manager.ensure(target)
                target_created = True
                target = replace(target, state="formatted")
                write_journal("formatted")
                self._docker_volume_manager.import_from_directory(
                    target,
                    operation_id=normalized_operation_id,
                    source=source,
                )
                write_journal("copied")
                self._docker_volume_manager.verify(target)
            except ManagedVolumeBackendError:
                if target_created:
                    try:
                        self._docker_volume_manager.remove(target)
                    except ManagedVolumeBackendError:
                        self._write_record(
                            replace(migrating, state="quarantined", writer_epoch=0)
                        )
                        raise
                self._write_record(replace(original, state="formatted"))
                remove_journal()
                raise
            write_journal("swapping")
            authoritative_target = self._write_record(target)
            write_journal("swapped")
            try:
                self._docker_volume_manager.remove(original)
            except ManagedVolumeBackendError:
                raise
            remove_journal()
            return authoritative_target

    def usage(self, workspace_id: str) -> ManagedVolumeUsage:
        """测量并写入卷用量。"""

        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if record is None or record.state == "quarantined":
                raise ManagedVolumeBackendError("managed volume is unavailable")
            if self._docker_volume_manager is not None:
                measurement = self._docker_volume_manager.measure(record)
            else:
                if record.state != "ready":
                    raise ManagedVolumeBackendError("managed loop volume usage requires a mounted writer")
                self._run_helper("verify", record)
                measurement = _measure_live_loop_tree(self._layout.mount_path(workspace_id))
            previous = self._read_usage_unlocked(workspace_id)
            generation = 1 if previous is None else previous.generation + 1
            delivered_generation = (
                0 if previous is None else previous.delivered_generation
            )
            return self._write_usage_unlocked(
                ManagedVolumeUsage(
                    schema_version=1,
                    workspace_id=workspace_id,
                    volume_id=record.volume_id,
                    logical_bytes_used=measurement.logical_bytes_used,
                    physical_bytes_used=measurement.physical_bytes_used,
                    inodes_used=measurement.inodes_used,
                    generation=generation,
                    measured_at=int(self._clock()),
                    delivered_generation=delivered_generation,
                )
            )

    def pending_usage(self, workspace_id: str) -> ManagedVolumeUsage | None:
        """返回未投递的用量记录。"""

        state_directory = self._layout.state_path(workspace_id)
        if state_directory.is_symlink():
            raise ManagedVolumeBackendError("managed volume state is unavailable")
        if not state_directory.exists():
            return None
        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if record is None or record.state == "quarantined":
                raise ManagedVolumeBackendError("managed volume is unavailable")
            usage = self._read_usage_unlocked(workspace_id)
            if (
                usage is None
                or not usage.pending
                or usage.volume_id != record.volume_id
            ):
                return None
            return usage

    def mark_usage_delivered(self, workspace_id: str, *, generation: int) -> bool:
        """标记用量代已投递。"""

        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise ManagedVolumeBackendError(
                "managed volume delivered generation is invalid"
            )
        with self._lock(workspace_id, create=False):
            usage = self._read_usage_unlocked(workspace_id)
            if usage is None or generation > usage.generation:
                raise ManagedVolumeBackendError(
                    "managed volume delivered generation differs"
                )
            if generation < usage.generation:
                return False
            if usage.delivered_generation == generation:
                return False
            self._write_usage_unlocked(
                replace(usage, delivered_generation=generation)
            )
            return True

    def prepare_runtime_tmp(self, workspace_id: str, *, writer_epoch: int) -> Path | None:
        """当前后端不支持受限 runtime tmp。"""

        # Legacy named-volume and loop backends cannot guarantee restricted host
        # bind flags here. Retain their existing secure /tmp tmpfs and the IDE's
        # quota-backed HOME TMPDIR defaults until they support an equivalent helper.
        return None

    def initialize_workspace(self, workspace_id: str, *, writer_epoch: int) -> None:
        """初始化工作区目录（仅命名卷后端）。"""

        if self._docker_volume_manager is None:
            return
        if isinstance(writer_epoch, bool) or not isinstance(writer_epoch, int) or writer_epoch < 1:
            raise ManagedVolumeBackendError("managed volume writer epoch is invalid")
        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if (
                record is None
                or record.state != "ready"
                or record.writer_epoch != writer_epoch
            ):
                raise ManagedVolumeBackendError(
                    "managed volume writer differs during initialization"
                )
            self._docker_volume_manager.initialize_workspace(record)

    def delete_volume(self, workspace_id: str, *, expected_volume_id: str) -> None:
        """销毁卷并清理状态目录。"""

        try:
            normalized_workspace_id = str(UUID(workspace_id))
            normalized_volume_id = str(UUID(expected_volume_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ManagedVolumeBackendError(
                "managed volume identity is invalid"
            ) from error
        if (
            normalized_workspace_id != workspace_id
            or normalized_volume_id != expected_volume_id
        ):
            raise ManagedVolumeBackendError("managed volume identity is invalid")
        state_directory = self._layout.state_path(workspace_id)
        if not state_directory.exists():
            return
        with self._lock(workspace_id, create=False):
            record = self._read_record_unlocked(workspace_id)
            if record is None or record.volume_id != expected_volume_id:
                raise ManagedVolumeBackendError("managed volume identity differs")
            if (record.writer_epoch or record.read_only or record.state != "formatted"
                    or self._replacement_path(workspace_id).exists()):
                raise ManagedVolumeBackendError("managed volume is not disposable")
            lock_path = state_directory / "operation.lock"
            allowed = {lock_path.name, self._record_path(workspace_id).name, self._usage_path(workspace_id).name}
            if any(entry.name not in allowed for entry in state_directory.iterdir()):
                raise ManagedVolumeBackendError("managed volume state contains an unknown entry")
            if self._docker_volume_manager is not None:
                self._docker_volume_manager.remove(record)
            else:
                result = self._run_helper("inspect", record)
                if result.state == "mounted":
                    raise ManagedVolumeBackendError("mounted volume is not disposable")
                _remove_owned_mount_directory(self._layout.mount_path(workspace_id))
                _remove_owned_image(self._layout.image_path(expected_volume_id))
            record_path = self._record_path(workspace_id)
            record_path.unlink()
            self._usage_path(workspace_id).unlink(missing_ok=True)
            lock_path.unlink()
            state_directory.rmdir()
            _fsync_directory(self._layout.state_root)

    def reconcile(
        self,
        expected_writers: Mapping[str, int],
    ) -> ManagedVolumeReconcileResult:
        """对账全部工作区：释放陈旧写入者、恢复瞬态。"""

        if not isinstance(expected_writers, Mapping):
            raise TypeError("expected_writers must be a mapping")
        released: list[str] = []
        verified: list[str] = []
        for state_entry in sorted(self._layout.state_root.iterdir()):
            try:
                workspace_id = str(UUID(state_entry.name))
            except ValueError as error:
                raise ManagedVolumeBackendError(
                    "managed volume state contains an unknown owner"
                ) from error
            if workspace_id != state_entry.name or state_entry.is_symlink() or not state_entry.is_dir():
                raise ManagedVolumeBackendError(
                    "managed volume state contains an unknown owner"
                )
            with self._lock(workspace_id, create=False):
                record = self._read_record_unlocked(workspace_id)
                if record is None:
                    raise ManagedVolumeBackendError(
                        "managed volume state contains an unknown entry"
                    )
                record = self._reconcile_replacement_unlocked(record)
                if record.state == "formatted":
                    if self._recover_formatted_unlocked(record):
                        released.append(workspace_id)
                    continue
                if record.state in {"allocating", "attached", "mounted", "detaching"}:
                    self._recover_transient_unlocked(record)
                    released.append(workspace_id)
                    continue
                if record.state == "migrating":
                    self._write_record(
                        replace(record, state="quarantined", writer_epoch=0)
                    )
                    continue
                if record.state != "ready":
                    continue
                expected_epoch = expected_writers.get(workspace_id)
                if expected_epoch == record.writer_epoch:
                    if self._docker_volume_manager is not None:
                        self._docker_volume_manager.verify(record)
                    else:
                        self._run_helper("verify", record)
                    verified.append(workspace_id)
                else:
                    self._detach_unlocked(record)
                    released.append(workspace_id)
        return ManagedVolumeReconcileResult(
            released_writer_workspace_ids=tuple(released),
            verified_writer_workspace_ids=tuple(verified),
        )


__all__ = [
    "DockerCommandResult",
    "DockerNamedVolumeManager",
    "DockerManagedVolumeHelper",
    "ManagedVolumeMeasurement",
    "ManagedVolumeUsage",
    "ManagedVolumeAttachment",
    "ManagedVolumeBackendError",
    "ManagedVolumeReconcileResult",
    "PortableManagedVolumeBackend",
    "SubprocessDockerCommandRunner",
]
