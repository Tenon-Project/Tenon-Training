"""离线命名卷迁移：独立候选 ext4 卷、持久日志与显式提交/撤回。"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator

from .managed_volume_backend import (
    DockerNamedVolumeManager, LocalLoopVolumeHelper, ManagedVolumeBackendError,
    PortableManagedVolumeBackend, SubprocessDockerCommandRunner, _atomic_json,
    _fsync_directory, _secure_directory,
)
from .managed_volume_contracts import ManagedVolumeLayout, ManagedVolumeRecord


@contextmanager
def deployment_lock(control_root: Path) -> Iterator[None]:
    """Agent 全生命周期和离线迁移互斥。"""
    _secure_directory(control_root)
    fd = os.open(control_root / "agent-deployment.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ManagedVolumeBackendError("Runtime Agent or offline migration is already running") from error
        yield
    finally:
        os.close(fd)


def _read_json(path: Path) -> dict[str, object]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
        raise ManagedVolumeBackendError("offline migration state is invalid")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ManagedVolumeBackendError("offline migration state is invalid")
    return value


def _assert_conversion_root_finished(control_root: Path, name: str) -> None:
    root = control_root / name
    if root.is_symlink():
        raise ManagedVolumeBackendError("offline migration journal directory is invalid")
    if not root.exists():
        return
    if not root.is_dir():
        raise ManagedVolumeBackendError("offline migration journal directory is invalid")
    for path in root.glob("*.json"):
        journal = _read_json(path)
        if (journal.get("schema_version") != 1 or journal.get("workspace_id") != path.stem
                or journal.get("stage") not in {"finalized", "rolled_back"}):
            raise ManagedVolumeBackendError("offline volume migration requires finalize or rollback")


def assert_no_unfinished_conversion(control_root: Path) -> None:
    """Any unfinished physical backend conversion fences ordinary Agent start."""
    for name in ("named-to-loop", "named-to-zfs"):
        _assert_conversion_root_finished(control_root, name)


def _image_sha(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class NamedVolumeCopier:
    """只用部署固定的 Agent 镜像将已验证命名卷只读复制至候选卷。"""

    def __init__(self, docker: str, agent_image: str) -> None:
        if re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", agent_image) is None:
            raise ManagedVolumeBackendError("offline migration Agent image must be digest-pinned")
        self.docker = docker
        self.image = agent_image
        self.manager = DockerNamedVolumeManager(docker_executable=docker, scanner_image=agent_image)
        self.runner = SubprocessDockerCommandRunner()

    def assert_offline(self) -> None:
        """拒绝仍运行的 Compose Agent，兼容未持有新部署锁的旧 Agent。"""
        result = self.runner.run((self.docker, "ps", "--quiet", "--filter", "label=com.docker.compose.service=workspace_runtime_agent"), timeout=20)
        if result.returncode or result.stdout.strip():
            raise ManagedVolumeBackendError("stop all workspace Runtime Agents before offline conversion")

    def assert_source(self, old: ManagedVolumeRecord) -> None:
        self.manager.verify(old)
        result = self.runner.run((self.docker, "ps", "--all", "--quiet", "--filter", f"volume={self.manager.name(old)}"), timeout=20)
        if result.returncode or result.stdout.strip():
            raise ManagedVolumeBackendError("source named volume still has a container attachment")

    def copy(self, old: ManagedVolumeRecord, target: Path) -> str:
        """同一隔离助手比较源/目标内容及元数据清单。"""
        self.assert_source(old)
        if not target.is_absolute() or "," in str(target) or any(ch.isspace() for ch in str(target)):
            raise ManagedVolumeBackendError("offline migration target path is invalid")
        script = ("from pathlib import Path; from workspace_runtime_agent.managed_volume_backend import _copy_managed_tree; "
                  "from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeGeometry; "
                  f"print(_copy_managed_tree(Path('/source'),Path('/target'),geometry=ManagedVolumeGeometry({old.bytes_logical_limit},{old.inodes_logical_limit})))")
        result = self.runner.run((self.docker, "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE", "--cap-add=FOWNER", "--security-opt=no-new-privileges:true",
            "--mount", f"type=volume,src={self.manager.name(old)},dst=/source,readonly,volume-nocopy",
            "--mount", f"type=bind,src={target},dst=/target", self.image, "python3", "-c", script), timeout=120)
        digest = result.stdout.strip()
        if result.returncode or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ManagedVolumeBackendError("offline migration copy/manifest verification failed; source preserved")
        return digest


class OfflineVolumeConverter:
    """在停止 Agent 的独占窗口准备所有候选卷；源命名卷永久保留到另行处置。"""

    def __init__(self, layout: ManagedVolumeLayout, copier: NamedVolumeCopier):
        self.layout = layout
        self.copier = copier
        self.root = layout.control_root / "named-to-loop"
        _secure_directory(self.root)

    def _record_path(self, workspace_id: str) -> Path:
        return self.layout.state_path(workspace_id) / "volume.json"

    def _journal_path(self, workspace_id: str) -> Path:
        # 复用 canonical UUID 校验，禁止任意路径。
        self.layout.state_path(workspace_id)
        return self.root / f"{workspace_id}.json"

    def _journal(self, workspace_id: str) -> dict[str, object] | None:
        path = self._journal_path(workspace_id)
        return _read_json(path) if path.exists() else None

    def _write(self, workspace_id: str, journal: dict[str, object]) -> None:
        _atomic_json(self._journal_path(workspace_id), journal, mode=0o600)

    def _records(self) -> tuple[ManagedVolumeRecord, ...]:
        records = []
        for path in sorted(self.layout.state_root.glob("*/volume.json")):
            if path.parent.is_symlink():
                raise ManagedVolumeBackendError("offline migration state directory is invalid")
            record = ManagedVolumeRecord.from_json(_read_json(path))
            if record.workspace_id != path.parent.name:
                raise ManagedVolumeBackendError("offline migration state identity differs")
            records.append(record)
        return tuple(records)

    def _staging(self, workspace_id: str) -> tuple[ManagedVolumeLayout, PortableManagedVolumeBackend]:
        root = self.root / workspace_id
        layout = ManagedVolumeLayout.from_data_root(root)
        return layout, PortableManagedVolumeBackend(layout=layout, helper=LocalLoopVolumeHelper(layout))

    def _discard_unverified(self, workspace_id: str) -> None:
        """只清理由本迁移日志拥有、未切换的候选，不触及源卷。"""
        staging, backend = self._staging(workspace_id)
        candidate = backend.read_record(workspace_id)
        if candidate is not None:
            writer = backend.current_writer(workspace_id)
            if writer is not None:
                backend.detach(workspace_id, writer_epoch=writer.writer_epoch)
            backend.delete_volume(workspace_id, expected_volume_id=candidate.volume_id)
        # 不盲删中间目录；存在未知镜像时由下一次人工检查处理。
        if any(staging.image_root.iterdir()):
            raise ManagedVolumeBackendError("offline migration contains unverified candidate images")

    def prepare_one(self, current: ManagedVolumeRecord) -> str:
        workspace_id = current.workspace_id
        journal = self._journal(workspace_id)
        if journal and journal["stage"] in {"finalized", "switched"}:
            candidate = ManagedVolumeRecord.from_json(journal["candidate"])
            if current.volume_id != candidate.volume_id or _image_sha(self.layout.image_path(candidate.volume_id)) != journal["image_sha256"]:
                raise ManagedVolumeBackendError("offline migrated volume differs")
            return str(journal["stage"])
        if journal and journal["stage"] == "rolled_back":
            # 撤回后的候选备份不再自动覆盖；由管理员归档旧日志后重新准备。
            raise ManagedVolumeBackendError("offline migration was rolled back; archive retained journal before a new conversion")
        old = ManagedVolumeRecord.from_json(journal["original"]) if journal else current
        if old.state != "formatted" or old.writer_epoch != 0 or old.read_only:
            raise ManagedVolumeBackendError("offline conversion requires a stopped formatted source")
        if current.volume_id != old.volume_id and not (journal and journal["stage"] == "verified"):
            raise ManagedVolumeBackendError("offline source identity differs")
        self.copier.assert_source(old)
        if self.layout.state_path(workspace_id).joinpath("replacement.json").exists():
            raise ManagedVolumeBackendError("offline source has an unfinished resize journal")
        if not journal or journal["stage"] == "copying":
            if journal:
                self._discard_unverified(workspace_id)
            journal = {"schema_version": 1, "workspace_id": workspace_id, "stage": "copying", "original": old.to_json()}
            self._write(workspace_id, journal)
            staging, backend = self._staging(workspace_id)
            attachment = backend.attach(geometry=old.geometry, workspace_id=workspace_id, uid=old.uid, gid=old.gid, writer_epoch=1)
            try:
                manifest = self.copier.copy(old, attachment.mount_path)
            finally:
                backend.detach(workspace_id, writer_epoch=1)
            candidate = backend.read_record(workspace_id)
            if candidate is None or candidate.state != "formatted":
                raise ManagedVolumeBackendError("offline candidate is not safely detached")
            source_path = staging.image_path(candidate.volume_id)
            journal = {**journal, "stage": "verified", "candidate": candidate.to_json(),
                       "manifest_sha256": manifest, "image_sha256": _image_sha(source_path)}
            self._write(workspace_id, journal)
        candidate = ManagedVolumeRecord.from_json(journal["candidate"])
        staging, _backend = self._staging(workspace_id)
        source_path = staging.image_path(candidate.volume_id)
        target = self.layout.image_path(candidate.volume_id)
        if source_path.exists() and target.exists():
            raise ManagedVolumeBackendError("offline candidate appears in multiple locations")
        if source_path.exists():
            if _image_sha(source_path) != journal["image_sha256"]:
                raise ManagedVolumeBackendError("offline candidate image digest differs")
            os.replace(source_path, target)
            _fsync_directory(self.layout.image_root)
            _fsync_directory(staging.image_root)
        if _image_sha(target) != journal["image_sha256"]:
            raise ManagedVolumeBackendError("offline candidate image digest differs")
        # 写入同一逻辑工作区的物理记录；原 named volume 仍按旧 ID 存在。
        _atomic_json(self._record_path(workspace_id), candidate.to_json(), mode=0o600)
        self._write(workspace_id, {**journal, "stage": "switched"})
        return "switched"

    def prepare_all(self) -> dict[str, str]:
        self.copier.assert_offline()
        return {record.workspace_id: self.prepare_one(record) for record in self._records()}

    def finalize_all(self) -> dict[str, str]:
        self.copier.assert_offline()
        records = self._records()
        for record in records:
            journal = self._journal(record.workspace_id)
            if not journal or journal["stage"] not in {"switched", "finalized"}:
                raise ManagedVolumeBackendError("all source volumes must be verified and switched before finalize")
            candidate = ManagedVolumeRecord.from_json(journal["candidate"])
            if record.volume_id != candidate.volume_id or _image_sha(self.layout.image_path(candidate.volume_id)) != journal["image_sha256"]:
                raise ManagedVolumeBackendError("offline candidate changed before finalize")
        result = {}
        for record in records:
            journal = self._journal(record.workspace_id)
            self._write(record.workspace_id, {**journal, "stage": "finalized", "finalized_at": int(time.time())})
            result[record.workspace_id] = "finalized"
        return result

    def rollback_all(self) -> dict[str, str]:
        self.copier.assert_offline()
        journals = tuple(_read_json(path) for path in sorted(self.root.glob("*.json")))
        if any(journal["stage"] == "finalized" for journal in journals):
            raise ManagedVolumeBackendError("finalized migration cannot roll back after new writes may have occurred")
        result = {}
        for journal in journals:
            if journal["stage"] == "rolled_back":
                continue
            old = ManagedVolumeRecord.from_json(journal["original"])
            self.copier.assert_source(old)
            if journal["stage"] == "copying":
                self._discard_unverified(old.workspace_id)
            _atomic_json(self._record_path(old.workspace_id), old.to_json(), mode=0o600)
            self._write(old.workspace_id, {**journal, "stage": "rolled_back"})
            result[old.workspace_id] = "rolled_back"
        return result


def main() -> int:
    """管理员显式离线执行，不接受业务 API 或节点随机命令。"""
    parser = argparse.ArgumentParser(description="Offline named volume to ext4 or native ZFS Dataset migration")
    parser.add_argument("action", choices=("prepare", "finalize", "rollback"))
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--agent-image", required=True)
    parser.add_argument("--target", choices=("loop_ext4", "zfs_dataset"), default="loop_ext4")
    parser.add_argument("--zfs-parent", help="Exact operator-owned ZFS Dataset parent (zfs_dataset only)")
    parser.add_argument("--confirm-offline", action="store_true", required=True)
    args = parser.parse_args()
    if (args.target == "zfs_dataset") != bool(args.zfs_parent):
        parser.error("--zfs-parent is required exactly when --target=zfs_dataset")
    docker = shutil.which("docker")
    if not docker:
        raise SystemExit("Docker is unavailable")
    layout = ManagedVolumeLayout.from_data_root(args.data_root)
    with deployment_lock(layout.control_root):
        if args.target == "zfs_dataset":
            _assert_conversion_root_finished(layout.control_root, "named-to-loop")
            # Execute the fixed ZFS host manager from the trusted native host,
            # not from the IDE or through an unrestricted Docker/ZFS shell.
            from .offline_zfs_conversion import OfflineZfsVolumeConverter, ZfsNamedVolumeCopier
            from .zfs_dataset import ZfsDatasetManager
            manager = ZfsDatasetManager(args.zfs_parent, layout.data_root)
            converter = OfflineZfsVolumeConverter(layout, ZfsNamedVolumeCopier(docker, args.agent_image), manager)
        else:
            _assert_conversion_root_finished(layout.control_root, "named-to-zfs")
            converter = OfflineVolumeConverter(layout, NamedVolumeCopier(docker, args.agent_image))
        if args.action == "prepare":
            outcome = converter.prepare_all()
        elif args.action == "finalize":
            outcome = converter.finalize_all()
        else:
            outcome = converter.rollback_all()
        print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
