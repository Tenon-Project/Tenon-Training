"""Workspace Runtime Agent 的部署前置检查。

校验部署环境变量、注册目录与凭据文件、镜像目录不可变性、宿主 cgroup/Docker
能力，并按所选卷后端执行真实的容量配额 canary 探测。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE = re.compile(r"^[^@\s]+@(sha256:[0-9a-f]{64})$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_DEPLOYMENT_REQUIRED = frozenset(
    {
        "WORKSPACE_RUNTIME_AGENT_IMAGE",
        "WORKSPACE_RUNTIME_ENROLLMENT_DIR",
        "WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE",
        "WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH",
        "WORKSPACE_RUNTIME_IPC_VOLUME_NAME",
        "WORKSPACE_RUNTIME_SECURITY_MODE",
    }
)
_ENROLLMENT_FIELDS = frozenset(
    {
        "WORKSPACE_RUNTIME_HOST_ID",
        "WORKSPACE_RUNTIME_HOST_INSTANCE_ID",
        "WORKSPACE_RUNTIME_AGENT_DIGEST",
        "WORKSPACE_GATEWAY_SERVER_NAME",
        "WORKSPACE_GATEWAY_HOST",
        "WORKSPACE_GATEWAY_CERTIFICATE_SHA256",
        "WORKSPACE_GATEWAY_CONTROL_PORT",
        "WORKSPACE_RUNTIME_CA_FILE",
        "WORKSPACE_AGENT_CERTIFICATE_FILE",
        "WORKSPACE_AGENT_PRIVATE_KEY_FILE",
    }
)
_BASELINE_CGROUP_CONTROLLERS = frozenset({"cpu", "memory", "pids"})
_HOSTILE_CGROUP_CONTROLLERS = _BASELINE_CGROUP_CONTROLLERS | {"io"}
_MANAGED_VOLUME_CANARY_SCHEMA_VERSION = 2
_CANARY_FIELDS = frozenset(
    {
        "schema_version",
        "maintenance_id",
        "format_version",
        "label_verified",
        "workspace_layout_initialized",
        "cross_container_persistence",
        "usage_measured",
        "remount",
        "crash_recovery",
        "cleanup_verified",
    }
)


def _read_env(path: Path, *, expected: frozenset[str], allow_extra: bool) -> dict[str, str]:
    """读取并逐行校验 env 文件，确保必需字段齐全且格式严格。

    Args:
        path: env 文件路径。
        expected: 必须出现的字段名集合。
        allow_extra: 是否允许出现 expected 之外的字段。

    Returns:
        字段名到值的映射。

    Raises:
        ValueError: 文件不是合规普通文件、某行格式非法、缺少必需字段或出现未允许字段。
    """
    _regular_file(path, maximum=64 * 1024)
    values: dict[str, str] = {}
    for number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"invalid environment line {number}")
        key, value = line.split("=", 1)
        if (
            not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", key)
            or key in values
            or not value
            or value != value.strip()
            or any(character in value for character in "\r\n\x00")
        ):
            raise ValueError(f"invalid environment line {number}")
        values[key] = value
    missing = sorted(expected - set(values))
    if missing:
        raise ValueError(f"missing environment field: {missing[0]}")
    if not allow_extra:
        unknown = sorted(set(values) - expected)
        if unknown:
            raise ValueError(f"unknown environment field: {unknown[0]}")
    return values


def _regular_file(path: Path, *, maximum: int) -> None:
    """校验路径是绝对路径下的普通文件且大小在允许区间内。

    Args:
        path: 待校验路径。
        maximum: 允许的最大字节数。

    Raises:
        ValueError: 路径为软链接、非普通文件，或大小越界。
    """
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError(f"file is invalid: {path}")
    if not 1 <= path.stat().st_size <= maximum:
        raise ValueError(f"file size is invalid: {path}")


def _private_file(path: Path) -> None:
    """校验文件为普通文件且权限不含任何组/其他位（仅属主可读写）。

    Args:
        path: 待校验的私钥或凭据文件路径。

    Raises:
        ValueError: 文件不合规，或权限过宽。
    """
    _regular_file(path, maximum=1024 * 1024)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError(f"private file permissions are too broad: {path}")


def _private_directory(path: Path) -> None:
    """校验目录存在且权限不含任何组/其他位。

    Args:
        path: 待校验目录路径。

    Raises:
        ValueError: 目录为软链接、不存在或权限过宽。
    """
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError(f"directory is invalid: {path}")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError(f"directory permissions are too broad: {path}")


def _canonical_uuid(value: str, field: str) -> str:
    """校验字符串是规范形式的小写 UUID。

    Args:
        value: 待校验字符串。
        field: 字段名，仅用于错误信息定位。

    Returns:
        原样返回的规范 UUID 字符串。

    Raises:
        ValueError: 无法解析为 UUID，或大小写/连字符形式不是规范写法。
    """
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as error:
        raise ValueError(f"{field} is invalid") from error
    if canonical != value:
        raise ValueError(f"{field} is invalid")
    return value


def _catalog(path: Path) -> None:
    """校验运行时镜像目录文件：结构合规且每条引用都锁定在不可变摘要上。

    Args:
        path: 镜像目录 JSON 文件路径。

    Raises:
        ValueError: JSON 无法解析、结构或 schema_version 不符、条目字段非法、引用未锚定同一摘要，或摘要重复。
    """
    _regular_file(path, maximum=1024 * 1024)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Runtime image catalog is invalid") from error
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "images"}
        or value["schema_version"] != 1
        or not isinstance(value["images"], list)
        or not 1 <= len(value["images"]) <= 128
    ):
        raise ValueError("Runtime image catalog is invalid")
    seen: set[str] = set()
    for entry in value["images"]:
        if not isinstance(entry, dict) or set(entry) != {"digest", "reference"}:
            raise ValueError("Runtime image catalog entry is invalid")
        digest = entry["digest"]
        reference = entry["reference"]
        if (
            not isinstance(digest, str)
            or not _DIGEST.fullmatch(digest)
            or not isinstance(reference, str)
            or not reference.endswith("@" + digest)
            or digest in seen
        ):
            raise ValueError("Runtime image catalog entry is mutable or duplicated")
        seen.add(digest)


def _mountinfo_path(value: str) -> Path:
    """还原 /proc/self/mountinfo 中被八进制转义的路径字段。

    Args:
        value: mountinfo 中的原始字段文本。

    Returns:
        解码空格、制表符、换行与反斜杠后的路径对象。
    """
    decoded = value
    for encoded, character in (
        ("\\040", " "),
        ("\\011", "\t"),
        ("\\012", "\n"),
        ("\\134", "\\"),
    ):
        decoded = decoded.replace(encoded, character)
    return Path(decoded)


def _workspace_mount(workspace_root: Path) -> tuple[str, tuple[str, ...]]:
    """从 mountinfo 中定位覆盖 Workspace Runtime 根目录的最内层挂载点。

    Args:
        workspace_root: 数据根目录的宿主路径。

    Returns:
        文件系统类型名与合并排序后的挂载选项元组。

    Raises:
        ValueError: mountinfo 不可读，或无法解析出覆盖该根目录的挂载。
    """
    resolved_root = workspace_root.resolve(strict=True)
    candidates: list[tuple[int, str, tuple[str, ...]]] = []
    mountinfo = Path("/proc/self/mountinfo")
    try:
        lines = mountinfo.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError("Linux mount information is unavailable") from error
    for line in lines:
        fields = line.split()
        try:
            separator = fields.index("-")
            mount_point = _mountinfo_path(fields[4]).resolve(strict=True)
            filesystem = fields[separator + 1]
            mount_options = fields[5].split(",")
            super_options = fields[separator + 3].split(",")
        except (IndexError, OSError, ValueError):
            continue
        if resolved_root != mount_point and mount_point not in resolved_root.parents:
            continue
        options = tuple(sorted(set(mount_options + super_options)))
        candidates.append((len(mount_point.parts), filesystem, options))
    if not candidates:
        raise ValueError("Workspace Runtime root mount could not be resolved")
    _depth, filesystem, options = max(candidates, key=lambda item: item[0])
    return filesystem, options


def _docker_capabilities() -> tuple[str, str]:
    """探测 Docker Server 的操作系统类型与 cgroup 版本。

    Returns:
        OSType 字符串与字符串化的 CgroupVersion。

    Raises:
        ValueError: docker CLI 不可用、探测命令失败或超时、响应超限或结构不完整。
    """
    executable = shutil.which("docker")
    if executable is None or not Path(executable).is_absolute():
        raise ValueError("Docker CLI is unavailable")
    try:
        completed = subprocess.run(
            (executable, "info", "--format", "{{json .}}"),
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Docker Server capability probe failed") from error
    if completed.returncode != 0 or len(completed.stdout) > 1024 * 1024:
        raise ValueError("Docker Server capability probe failed")
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("Docker Server capability response is invalid") from error
    if not isinstance(value, dict):
        raise ValueError("Docker Server capability response is invalid")
    os_type = value.get("OSType")
    cgroup_version = value.get("CgroupVersion")
    if not isinstance(os_type, str) or not isinstance(cgroup_version, (int, str)):
        raise ValueError("Docker Server capability response is incomplete")
    return os_type, str(cgroup_version)


def _probe_host_capabilities(workspace_root: Path) -> dict[str, object]:
    """采集宿主侧能力快照：平台、cgroup 控制器、Docker 信息与工作区文件系统。

    Args:
        workspace_root: 数据根目录的宿主路径。

    Returns:
        含 platform、cgroup_version、cgroup_controllers、docker_os_type、
        docker_cgroup_version、workspace_filesystem、workspace_mount_options 的字典。

    Raises:
        ValueError: 平台非 Linux、cgroup v2 控制器不可读、挂载无法解析或 Docker 探测失败。
    """
    if sys.platform != "linux":
        raise ValueError("Workspace Runtime Agent requires a Linux Host")
    controllers_path = Path("/sys/fs/cgroup/cgroup.controllers")
    if controllers_path.is_file():
        try:
            controllers = sorted(
                set(controllers_path.read_text(encoding="utf-8").split())
            )
        except (OSError, UnicodeDecodeError) as error:
            raise ValueError("cgroup v2 controllers are unavailable") from error
        cgroup_version = 2
    else:
        controllers = []
        cgroup_version = 1
    filesystem, mount_options = _workspace_mount(workspace_root)
    docker_os_type, docker_cgroup_version = _docker_capabilities()
    return {
        "platform": sys.platform,
        "cgroup_version": cgroup_version,
        "cgroup_controllers": controllers,
        "docker_os_type": docker_os_type,
        "docker_cgroup_version": docker_cgroup_version,
        "workspace_filesystem": filesystem,
        "workspace_mount_options": list(mount_options),
    }


def _validate_host_capabilities(
    capabilities: Mapping[str, object],
    *,
    security_mode: str,
) -> dict[str, object]:
    """校验宿主能力快照满足 Workspace Runtime Agent 的强制要求。

    要求 Linux 平台、cgroup v2、基线 cpu/memory/pids 控制器；hostile_multi_tenant
    模式额外要求 io 控制器，用于磁盘 IO 配额隔离。

    Args:
        capabilities: 由 _probe_host_capabilities 采集的原始能力快照。
        security_mode: 安全模式，trusted_single_tenant 或 hostile_multi_tenant。

    Returns:
        类型规范化后的能力快照。

    Raises:
        ValueError: 快照字段缺失或类型非法、平台/cgroup 版本/Docker 不满足要求，或缺少必需控制器。
    """
    required_fields = {
        "platform",
        "cgroup_version",
        "cgroup_controllers",
        "docker_os_type",
        "docker_cgroup_version",
        "workspace_filesystem",
        "workspace_mount_options",
    }
    if set(capabilities) != required_fields:
        raise ValueError("Workspace Runtime Host capability response is invalid")
    platform = capabilities["platform"]
    controllers_value = capabilities["cgroup_controllers"]
    mount_options_value = capabilities["workspace_mount_options"]
    if (
        not isinstance(platform, str)
        or not isinstance(controllers_value, (list, tuple))
        or not all(isinstance(item, str) for item in controllers_value)
        or not isinstance(mount_options_value, (list, tuple))
        or not all(isinstance(item, str) for item in mount_options_value)
    ):
        raise ValueError("Workspace Runtime Host capability response is invalid")
    controllers = frozenset(controllers_value)
    mount_options = frozenset(mount_options_value)
    if platform != "linux":
        raise ValueError("Workspace Runtime Agent requires a Linux Host")
    if capabilities["cgroup_version"] != 2:
        raise ValueError("Workspace Runtime Agent requires cgroup v2")
    missing = sorted(_BASELINE_CGROUP_CONTROLLERS - controllers)
    if missing:
        raise ValueError(f"missing cgroup controller: {missing[0]}")
    if capabilities["docker_os_type"] != "linux":
        raise ValueError("Workspace Runtime Agent requires a Linux Docker Server")
    if str(capabilities["docker_cgroup_version"]) != "2":
        raise ValueError("Workspace Runtime Agent requires Docker cgroup v2")
    if security_mode == "hostile_multi_tenant":
        missing = sorted(_HOSTILE_CGROUP_CONTROLLERS - controllers)
        if missing:
            raise ValueError(f"missing cgroup controller: {missing[0]}")
    return {
        "platform": platform,
        "cgroup_version": 2,
        "cgroup_controllers": sorted(controllers),
        "docker_os_type": str(capabilities["docker_os_type"]),
        "docker_cgroup_version": str(capabilities["docker_cgroup_version"]),
        "workspace_filesystem": str(capabilities["workspace_filesystem"]),
        "workspace_mount_options": sorted(mount_options),
    }


def _validate_managed_volume_canary(value: Mapping[str, object]) -> dict[str, object]:
    """校验命名卷 canary 探测结果，确认全部持久化与配额检查均通过。

    Args:
        value: canary 子进程输出的原始映射。

    Returns:
        规范化后的 canary 结果字典。

    Raises:
        ValueError: 字段集合或 schema 版本不符、maintenance_id 非规范 UUID、格式版本不符，或任一检查项非 True。
    """
    if not isinstance(value, Mapping) or set(value) != _CANARY_FIELDS:
        raise ValueError("managed volume canary response is invalid")
    if value["schema_version"] != _MANAGED_VOLUME_CANARY_SCHEMA_VERSION:
        raise ValueError("managed volume canary schema is invalid")
    maintenance_id = _canonical_uuid(
        str(value["maintenance_id"]),
        "managed volume canary maintenance_id",
    )
    if value["format_version"] != "managed-volume.v1":
        raise ValueError("managed volume canary format is invalid")
    checks = (
        "label_verified",
        "workspace_layout_initialized",
        "cross_container_persistence",
        "usage_measured",
        "remount",
        "crash_recovery",
        "cleanup_verified",
    )
    if any(value[field] is not True for field in checks):
        raise ValueError("managed volume canary did not pass")
    return {
        "schema_version": _MANAGED_VOLUME_CANARY_SCHEMA_VERSION,
        "maintenance_id": maintenance_id,
        "format_version": "managed-volume.v1",
        **{field: True for field in checks},
    }


def _probe_managed_volume(data_root: Path, image_reference: str) -> Mapping[str, object]:
    """以子进程运行 managed_volume_canary.py，采集命名卷后端探测结果。

    Args:
        data_root: 数据根目录的宿主路径。
        image_reference: Agent 镜像引用。

    Returns:
        canary 子进程 stdout 解析出的原始映射。

    Raises:
        ValueError: 子进程无法完成、返回非零、输出超限或 JSON 结构非法。
    """
    executable = Path(__file__).with_name("managed_volume_canary.py")
    try:
        completed = subprocess.run(
            (
                sys.executable,
                str(executable),
                "--data-root",
                str(data_root),
                "--image",
                image_reference,
            ),
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("managed volume canary could not complete") from error
    if completed.returncode != 0 or len(completed.stdout) > 128 * 1024:
        raise ValueError("managed volume canary failed")
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("managed volume canary response is invalid") from error
    if not isinstance(value, dict):
        raise ValueError("managed volume canary response is invalid")
    return value


def _probe_loop_volume(data_root: Path, image_reference: str) -> dict[str, object]:
    """在最小权限容器内验证 loop ext4 后端的真实配额与挂载传播能力。

    使用真实 ext4、ENOSPC 与 Docker 挂载传播做验证，不以命名卷 canary 替代。

    Args:
        data_root: 数据根目录的宿主路径，以 rshared 方式挂入容器。
        image_reference: Agent 镜像引用。

    Returns:
        loop_ext4 后端的能力声明字典。

    Raises:
        ValueError: 探测容器无法完成，或未通过（需检查专用 Linux rshared 挂载与 loop 设备）。
    """
    try:
        result = subprocess.run(("docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--cap-add=SYS_ADMIN", "--cap-add=MKNOD", "--cap-add=DAC_OVERRIDE",
            "--cap-add=DAC_READ_SEARCH", "--cap-add=CHOWN", "--cap-add=FOWNER", "--security-opt=no-new-privileges:true",
            "--device=/dev/loop-control:/dev/loop-control:rwm", "--device-cgroup-rule=b 7:* rwm",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m", "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-v", f"{data_root}:{data_root}:rshared", image_reference, "python3", "-c",
            "from pathlib import Path; from workspace_runtime_agent.managed_volume_backend import verify_loop_backend; "
            f"verify_loop_backend(data_root=Path({str(data_root)!r}),daemon_data_root=Path({str(data_root)!r}),docker_executable='/usr/bin/docker',agent_image={image_reference!r})"),
            check=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("loop ext4 quota preflight could not complete") from error
    if result.returncode:
        raise ValueError("loop ext4 quota preflight failed; verify dedicated Linux rshared mount and loop devices")
    return {"format_version": "loop_ext4", "disk_hard_quota": True, "inode_quota": True, "docker_mount_visible": True}


def _probe_zfs_volume(data_root: Path, image_reference: str, socket_dir: Path) -> dict[str, object]:
    """在最小权限容器内验证 ZFS 数据集后端的配额与挂载可见性。

    通过只读挂载宿主 helper 的 Unix domain socket，在容器内复验 ZFS 数据集客户端。

    Args:
        data_root: 数据根目录的宿主路径。
        image_reference: Agent 镜像引用。
        socket_dir: 宿主 helper socket 所在目录。

    Returns:
        zfs_dataset 后端的能力声明字典。

    Raises:
        ValueError: socket 目录不合规、helper.sock 不存在，或探测未通过。
    """
    _private_directory(socket_dir)
    if not (socket_dir / "helper.sock").is_socket():
        raise ValueError("Native ZFS host helper socket is unavailable")
    try:
        result = subprocess.run(("docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--cap-add=DAC_OVERRIDE", "--security-opt=no-new-privileges:true",
            "--cpus", "0.5", "--memory", "256m", "--pids-limit", "64",
            "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-v", f"{socket_dir}:/run/workspace-zfs:ro",
            "-v", f"{data_root}:{data_root}:rshared", image_reference, "python3", "-c",
            "from pathlib import Path; from workspace_runtime_agent.zfs_dataset import ZfsDatasetClient,verify_zfs_backend; "
            f"verify_zfs_backend(data_root=Path({str(data_root)!r}),manager=ZfsDatasetClient(Path('/run/workspace-zfs/helper.sock')),docker_executable='/usr/bin/docker',agent_image={image_reference!r})"),
            check=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("ZFS dataset quota preflight could not complete") from error
    if result.returncode:
        raise ValueError("ZFS dataset quota preflight failed; verify host helper, reserve and mount visibility")
    return {"format_version": "zfs_dataset", "disk_hard_quota": True, "inode_quota": False,
            "disk_quota_metric": "referenced_bytes", "docker_mount_visible": True}


def preflight(
    deployment_env: Path,
    *,
    probe_host: Callable[[Path], Mapping[str, object]] | None = None,
    probe_managed_volume: (
        Callable[[Path, str], Mapping[str, object]] | None
    ) = None,
) -> dict[str, object]:
    """对一份 Workspace Runtime Agent 部署做完整前置检查。

    Args:
        deployment_env: 部署环境变量文件路径。
        probe_host: 宿主能力探测回调，缺省使用真实探测。
        probe_managed_volume: 命名卷 canary 探测回调，仅在 named 后端且未指定其它后端时使用。

    Returns:
        含 agent_digest、gateway_host、gateway_port、host_capabilities、
        managed_volume_canary、host_id、security_mode 的检查结果。

    Raises:
        ValueError: 任一环境变量、注册凭据、镜像摘要、目录权限、能力或 canary 检查不通过。
    """
    deployment = _read_env(
        deployment_env,
        expected=_DEPLOYMENT_REQUIRED,
        allow_extra=True,
    )
    image = deployment["WORKSPACE_RUNTIME_AGENT_IMAGE"]
    image_match = _IMAGE.fullmatch(image)
    if image_match is None:
        raise ValueError("Workspace Runtime Agent image must use an immutable sha256 digest")

    enrollment_dir = Path(deployment["WORKSPACE_RUNTIME_ENROLLMENT_DIR"])
    _private_directory(enrollment_dir)
    enrollment_file = enrollment_dir / "workspace-runtime.env"
    _private_file(enrollment_file)
    enrollment = _read_env(
        enrollment_file,
        expected=_ENROLLMENT_FIELDS,
        allow_extra=False,
    )
    if enrollment["WORKSPACE_RUNTIME_AGENT_DIGEST"] != image_match.group(1):
        raise ValueError("Workspace Runtime Agent image digest differs from enrollment")

    expected_files = {
        "WORKSPACE_RUNTIME_CA_FILE": enrollment_dir / "ca.pem",
        "WORKSPACE_AGENT_CERTIFICATE_FILE": enrollment_dir / "agent.pem",
        "WORKSPACE_AGENT_PRIVATE_KEY_FILE": enrollment_dir / "agent.key",
    }
    for field, expected_path in expected_files.items():
        supplied = Path(enrollment[field])
        if supplied != expected_path:
            raise ValueError(f"{field} differs from the enrollment directory")
        if field == "WORKSPACE_AGENT_PRIVATE_KEY_FILE":
            _private_file(supplied)
        else:
            _regular_file(supplied, maximum=1024 * 1024)

    data_root = Path(deployment["WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH"])
    _private_directory(data_root)
    _catalog(Path(deployment["WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE"]))
    ipc_volume_name = deployment["WORKSPACE_RUNTIME_IPC_VOLUME_NAME"]
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", ipc_volume_name) is None:
        raise ValueError("Workspace Runtime IPC volume name is invalid")

    mode = deployment["WORKSPACE_RUNTIME_SECURITY_MODE"]
    volume_backend = deployment.get("WORKSPACE_RUNTIME_VOLUME_BACKEND", "named")
    if volume_backend not in {"named", "loop_ext4", "zfs_dataset"}:
        raise ValueError("Workspace Runtime volume backend is invalid")
    if mode not in {"trusted_single_tenant", "hostile_multi_tenant"}:
        raise ValueError("Workspace Runtime security mode is invalid")
    if mode == "hostile_multi_tenant" and volume_backend in {"named", "zfs_dataset"}:
        raise ValueError(
            "Docker named volume storage cannot satisfy hostile_multi_tenant"
        )
    capabilities = _validate_host_capabilities(
        (probe_host or _probe_host_capabilities)(
            data_root
        ),
        security_mode=mode,
    )
    if volume_backend == "zfs_dataset":
        socket_dir = Path(deployment.get("WORKSPACE_RUNTIME_ZFS_SOCKET_DIR_HOST_PATH", ""))
        canary = _probe_zfs_volume(data_root, image, socket_dir)
    elif volume_backend == "loop_ext4":
        canary = _probe_loop_volume(data_root, image)
    else:
        canary = _validate_managed_volume_canary((probe_managed_volume or _probe_managed_volume)(data_root, image))
    host_id = _canonical_uuid(
        enrollment["WORKSPACE_RUNTIME_HOST_ID"],
        "WORKSPACE_RUNTIME_HOST_ID",
    )
    _canonical_uuid(
        enrollment["WORKSPACE_RUNTIME_HOST_INSTANCE_ID"],
        "WORKSPACE_RUNTIME_HOST_INSTANCE_ID",
    )
    gateway_host = enrollment["WORKSPACE_GATEWAY_HOST"]
    if not _HOST.fullmatch(gateway_host):
        raise ValueError("Workspace Runtime Gateway host is invalid")
    if not _FINGERPRINT.fullmatch(
        enrollment["WORKSPACE_GATEWAY_CERTIFICATE_SHA256"]
    ):
        raise ValueError("Workspace Runtime Gateway fingerprint is invalid")
    try:
        gateway_port = int(enrollment["WORKSPACE_GATEWAY_CONTROL_PORT"])
    except ValueError as error:
        raise ValueError("Workspace Runtime Gateway port is invalid") from error
    if not 1 <= gateway_port <= 65535:
        raise ValueError("Workspace Runtime Gateway port is invalid")
    return {
        "agent_digest": enrollment["WORKSPACE_RUNTIME_AGENT_DIGEST"],
        "gateway_host": gateway_host,
        "gateway_port": gateway_port,
        "host_capabilities": capabilities,
        "managed_volume_canary": canary,
        "host_id": host_id,
        "security_mode": mode,
    }


def main(argv: list[str] | None = None) -> int:
    """命令行入口：执行前置检查并把结果以 JSON 输出到 stdout。

    Args:
        argv: 命令行参数列表，缺省时读取 sys.argv。

    Returns:
        检查成功返回 0；检查失败时由 argparse.exit 以状态码 2 退出。
    """
    parser = argparse.ArgumentParser(
        description="Validate a remote Workspace Runtime Agent deployment",
    )
    parser.add_argument("--deployment-env", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        result = preflight(arguments.deployment_env.expanduser().resolve())
    except (OSError, UnicodeDecodeError, ValueError) as error:
        parser.exit(2, f"error: {error}\n")
    json.dump(result, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
