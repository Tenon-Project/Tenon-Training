"""受管卷金丝雀检测：在隔离容器中验证 Docker 命名卷的标签、布局、持久化、用量、重挂载、崩溃恢复与清理。"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from uuid import UUID, uuid4, uuid5


PLUGIN_ROOT = next(p for p in Path(__file__).resolve().parents if (p / "plugin.yaml").is_file())
ROOT = next(p for p in PLUGIN_ROOT.parents if (p / "manage.py").is_file())
sys.path.insert(0, str(PLUGIN_ROOT / "python"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.apps.plugin.core.python_paths import register_plugin_python_paths


register_plugin_python_paths(ROOT)

from workspace_runtime_agent.managed_volume_backend import (  # noqa: E402
    DockerNamedVolumeManager,
    PortableManagedVolumeBackend,
)
from workspace_runtime_agent.managed_volume_contracts import (  # noqa: E402
    MANAGED_VOLUME_FORMAT_VERSION,
    MANAGED_VOLUME_SCHEMA_VERSION,
    ManagedVolumeGeometry,
    ManagedVolumeLayout,
)


_IMAGE = re.compile(r"^(?:[^\s@]+@sha256:|sha256:)[0-9a-f]{64}$")
_MAXIMUM_OUTPUT = 64 * 1024
_GEOMETRY = ManagedVolumeGeometry(
    bytes_logical_limit=32 * 1024**2,
    inodes_logical_limit=512,
)


class ManagedVolumeCanaryError(RuntimeError):
    """受管卷金丝雀检测失败时抛出。"""
    pass


@lru_cache(maxsize=1)
def _docker_executable() -> str:
    """定位并校验 Docker 可执行文件的绝对路径（结果缓存）。"""
    candidate = shutil.which("docker")
    if candidate is None:
        raise ManagedVolumeCanaryError("Docker executable is unavailable")
    path = Path(candidate)
    if not path.is_absolute() or path.name != "docker":
        raise ManagedVolumeCanaryError("Docker executable is invalid")
    return str(path)


@dataclass(frozen=True, slots=True)
class CanaryIds:
    """金丝雀身份集合：维护、工作区与卷的 UUID。"""
    maintenance_id: str
    workspace_id: str
    volume_id: str

    @classmethod
    def create(cls, maintenance_id: UUID | None = None) -> CanaryIds:
        """由给定或新生成的维护 id 派生一套金丝雀身份。"""
        owner = maintenance_id or uuid4()
        return cls(
            maintenance_id=str(owner),
            workspace_id=str(uuid5(owner, "workspace")),
            volume_id=str(uuid5(owner, "volume")),
        )

    def uuid_factory(self):
        """返回只允许产出一次固定卷 id 的 UUID 工厂。"""
        yielded = False

        def create() -> UUID:
            """首次调用产出固定卷 UUID，再次调用抛异常。"""
            nonlocal yielded
            if yielded:
                raise ManagedVolumeCanaryError("canary allocated an unexpected volume")
            yielded = True
            return UUID(self.volume_id)

        return create


def _docker(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[bytes]:
    """校验并执行 Docker 命令，限制参数合法性、超时与输出大小。"""
    if (
        not argv
        or argv[0] != _docker_executable()
        or not 0 < timeout <= 120
        or not all(
            isinstance(item, str)
            and item
            and "\x00" not in item
            and "\n" not in item
            and "\r" not in item
            for item in argv
        )
    ):
        raise ManagedVolumeCanaryError("managed volume canary command is invalid")
    try:
        completed = subprocess.run(
            tuple(argv),
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ManagedVolumeCanaryError("managed volume canary command failed") from error
    if len(completed.stdout) > _MAXIMUM_OUTPUT or len(completed.stderr) > _MAXIMUM_OUTPUT:
        raise ManagedVolumeCanaryError("managed volume canary output is invalid")
    return completed


def _run_volume(
    *,
    volume_name: str,
    image_reference: str,
    command: str,
    read_only: bool,
) -> None:
    """在挂载指定卷的无网络隔离容器中执行一次探测命令。"""
    mount = f"type=volume,src={volume_name},dst=/workspace,volume-nocopy"
    if read_only:
        mount += ",readonly"
    result = _docker(
        (
            _docker_executable(),
            "run",
            "--rm",
            "--network=none",
            "--mount",
            mount,
            image_reference,
            "sh",
            "-ec",
            command,
        ),
        timeout=60,
    )
    if result.returncode != 0:
        raise ManagedVolumeCanaryError("managed volume canary container probe failed")


def run_canary(
    data_root: Path,
    image_reference: str,
    *,
    ids: CanaryIds | None = None,
) -> dict[str, object]:
    """执行受管卷金丝雀全流程检测并返回各项验证结果。"""
    if (
        not data_root.is_absolute()
        or data_root.is_symlink()
        or not data_root.is_dir()
        or _IMAGE.fullmatch(image_reference) is None
    ):
        raise ManagedVolumeCanaryError("managed volume canary arguments are invalid")
    owner_ids = ids or CanaryIds.create()
    layout = ManagedVolumeLayout.from_data_root(data_root)
    backend = PortableManagedVolumeBackend(
        layout=layout,
        docker_volume_manager=DockerNamedVolumeManager(
            docker_executable=_docker_executable(),
            scanner_image=image_reference,
        ),
        uuid_factory=owner_ids.uuid_factory(),
    )
    result: dict[str, object] = {
        "schema_version": MANAGED_VOLUME_SCHEMA_VERSION,
        "maintenance_id": owner_ids.maintenance_id,
        "format_version": MANAGED_VOLUME_FORMAT_VERSION,
        "label_verified": False,
        "workspace_layout_initialized": False,
        "cross_container_persistence": False,
        "usage_measured": False,
        "remount": False,
        "crash_recovery": False,
        "cleanup_verified": False,
    }
    try:
        attachment = backend.attach(
            geometry=_GEOMETRY,
            workspace_id=owner_ids.workspace_id,
            uid=os.geteuid(),
            gid=os.getegid(),
            writer_epoch=1,
        )
        if attachment.volume_id != owner_ids.volume_id or not attachment.docker_volume_name:
            raise ManagedVolumeCanaryError("managed volume canary identity differs")
        result["label_verified"] = True
        backend.initialize_workspace(owner_ids.workspace_id, writer_epoch=1)
        _run_volume(
            volume_name=attachment.docker_volume_name,
            image_reference=image_reference,
            command=(
                "test -d /workspace/project && test -d /workspace/home && "
                "test -d /workspace/code-server/config && "
                "test -d /workspace/code-server/user-data && "
                "test -d /workspace/code-server/extensions"
            ),
            read_only=True,
        )
        result["workspace_layout_initialized"] = True
        _run_volume(
            volume_name=attachment.docker_volume_name,
            image_reference=image_reference,
            command="printf canary > /workspace/.tenon-canary",
            read_only=False,
        )
        _run_volume(
            volume_name=attachment.docker_volume_name,
            image_reference=image_reference,
            command='test "$(cat /workspace/.tenon-canary)" = canary',
            read_only=True,
        )
        result["cross_container_persistence"] = True
        usage = backend.usage(owner_ids.workspace_id)
        result["usage_measured"] = (
            usage.logical_bytes_used >= 6
            and usage.physical_bytes_used >= usage.logical_bytes_used
            and usage.inodes_used >= 2
        )
        backend.detach(owner_ids.workspace_id, writer_epoch=1)
        attachment = backend.attach(
            geometry=_GEOMETRY,
            workspace_id=owner_ids.workspace_id,
            uid=os.geteuid(),
            gid=os.getegid(),
            writer_epoch=2,
        )
        _run_volume(
            volume_name=attachment.docker_volume_name,
            image_reference=image_reference,
            command='test "$(cat /workspace/.tenon-canary)" = canary',
            read_only=True,
        )
        result["remount"] = True
        backend.detach(owner_ids.workspace_id, writer_epoch=2)
        record = backend.read_record(owner_ids.workspace_id)
        if record is None:
            raise ManagedVolumeCanaryError("managed volume canary state is unavailable")
        backend._write_record(replace(record, state="attached"))
        reconciliation = backend.reconcile({})
        recovered = backend.read_record(owner_ids.workspace_id)
        result["crash_recovery"] = (
            reconciliation.released_writer_workspace_ids == (owner_ids.workspace_id,)
            and recovered is not None
            and recovered.state == "formatted"
        )
    finally:
        record = backend.read_record(owner_ids.workspace_id)
        if record is not None:
            backend.delete_volume(
                owner_ids.workspace_id,
                expected_volume_id=record.volume_id,
            )
        result["cleanup_verified"] = backend.read_record(owner_ids.workspace_id) is None
    if any(
        result[field] is not True
        for field in (
            "label_verified",
            "workspace_layout_initialized",
            "cross_container_persistence",
            "usage_measured",
            "remount",
            "crash_recovery",
            "cleanup_verified",
        )
    ):
        raise ManagedVolumeCanaryError("managed volume canary did not pass")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：解析参数、运行金丝雀检测并以 JSON 输出结果。"""
    parser = argparse.ArgumentParser(description="Probe Workspace Docker named volumes")
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--image", required=True)
    arguments = parser.parse_args(argv)
    try:
        result = run_canary(arguments.data_root.expanduser().resolve(), arguments.image)
    except (OSError, ValueError, ManagedVolumeCanaryError):
        parser.exit(2, "error: managed volume canary failed\n")
    json.dump(result, sys.stdout, ensure_ascii=True, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
