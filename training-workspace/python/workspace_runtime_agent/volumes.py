"""工作区卷控制器模块：管理卷挂载、fencing、恢复点、迁移与孤儿清理。"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable
from uuid import NAMESPACE_URL, UUID, uuid5

from workspace_runtime_contracts import (
    RuntimeRecoveryCreateCommand,
    RuntimeRecoveryDeleteCommand,
    RuntimeRecoveryRestoreCommand,
    RuntimeVolumeDeleteCommand,
    RuntimeVolumeMigrateCommand,
)

from .managed_volume_backend import (
    ManagedVolumeBackendError,
    PortableManagedVolumeBackend,
)
from .managed_volume_contracts import (
    ManagedVolumeContractError,
    ManagedVolumeGeometry,
    ManagedVolumeLayout,
)
from .runtime import WorkspaceVolumeMount
from .restricted_tmp_mount import verify_agent_alias


_VOLUME_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="workspace-volume",
)
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./-]+$")


class VolumeFenceError(RuntimeError):
    """卷 fencing 操作违反安全约束时抛出的异常。"""

    pass


class WorkspaceVolumeController:
    """工作区卷控制器：封装受管卷后端的挂载、恢复、迁移与用量查询。"""

    def __init__(
        self,
        *,
        layout: ManagedVolumeLayout,
        managed_backend: PortableManagedVolumeBackend,
        maximum_recovery_bytes: int = 100 * 1024**3,
        ownership_applier: Callable[[Path, int, int], None] | None = None,
    ) -> None:
        """初始化卷控制器，校验布局与恢复大小上限。"""
        if not isinstance(layout, ManagedVolumeLayout):
            raise TypeError("layout must be ManagedVolumeLayout")
        if (
            isinstance(maximum_recovery_bytes, bool)
            or not isinstance(maximum_recovery_bytes, int)
            or not 1024**2 <= maximum_recovery_bytes <= 10 * 1024**4
        ):
            raise VolumeFenceError("workspace recovery size limit is invalid")
        self._layout = layout
        self._root = layout.mount_root
        self._recovery_root = layout.control_root / "recoveries"
        self._maximum_recovery_bytes = maximum_recovery_bytes
        self._managed_backend = managed_backend
        self._ownership = ownership_applier or self._apply_ownership

    async def create_recovery_point(
        self,
        command: RuntimeRecoveryCreateCommand,
    ) -> dict[str, object]:
        """异步创建恢复点（委托线程池执行同步实现）。"""
        if not isinstance(command, RuntimeRecoveryCreateCommand):
            raise TypeError("command must be RuntimeRecoveryCreateCommand")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._create_recovery_point,
            command,
        )

    async def migrate_volume(
        self,
        command: RuntimeVolumeMigrateCommand,
    ) -> dict[str, object]:
        """异步执行卷迁移（委托线程池执行同步实现）。"""
        if not isinstance(command, RuntimeVolumeMigrateCommand):
            raise TypeError("command must be RuntimeVolumeMigrateCommand")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._migrate_volume,
            command,
        )

    async def restore_recovery_point(
        self,
        command: RuntimeRecoveryRestoreCommand,
    ) -> dict[str, object]:
        """异步恢复恢复点（委托线程池执行同步实现）。"""
        if not isinstance(command, RuntimeRecoveryRestoreCommand):
            raise TypeError("command must be RuntimeRecoveryRestoreCommand")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._restore_recovery_point,
            command,
        )

    async def delete_recovery_point(
        self,
        command: RuntimeRecoveryDeleteCommand,
    ) -> dict[str, object]:
        """异步删除恢复点（委托线程池执行同步实现）。"""
        if not isinstance(command, RuntimeRecoveryDeleteCommand):
            raise TypeError("command must be RuntimeRecoveryDeleteCommand")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._delete_recovery_point,
            command,
        )

    async def delete_volume(self, command: RuntimeVolumeDeleteCommand) -> dict[str, object]:
        """异步删除卷（委托线程池执行同步实现）。"""
        if not isinstance(command, RuntimeVolumeDeleteCommand):
            raise TypeError("command must be RuntimeVolumeDeleteCommand")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_VOLUME_EXECUTOR, self._delete_volume, command)

    async def read_extension_receipt(self, workspace_id: str) -> dict[str, object] | None:
        """读取 code-server 安装器写入的受管扩展回执。

        回执属于 Workspace 插件数据面事实；Agent 只读取卷内固定文件，随后
        通过已认证 Runtime 事件隧道转发，不把卷路径或文件内容暴露给容器。
        """
        if type(workspace_id) is not str or not re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            workspace_id,
        ):
            raise VolumeFenceError("workspace extension receipt identity is invalid")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._read_extension_receipt,
            workspace_id,
        )

    def _read_extension_receipt(self, workspace_id: str) -> dict[str, object] | None:
        """同步读取卷内受管扩展回执文件并校验安全性。"""
        root = self._workspace_path(workspace_id, create=False)
        path = root / "code-server" / "extensions" / ".tenon-managed-extensions.json"
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        if (
            not stat.S_ISREG(metadata.st_mode)
            or path.is_symlink()
            or metadata.st_size > 64 * 1024
            or metadata.st_mode & 0o077
        ):
            raise VolumeFenceError("workspace extension receipt is unsafe")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VolumeFenceError("workspace extension receipt is invalid") from error
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "state", "manifest_revision", "applied_at", "extensions"}
            or value["schema_version"] != 1
            or value["state"] != "applied"
            or type(value["manifest_revision"]) is not int
            or value["manifest_revision"] < 0
            or type(value["applied_at"]) is not str
            or not isinstance(value["extensions"], list)
            or len(value["extensions"]) > 32
        ):
            raise VolumeFenceError("workspace extension receipt is invalid")
        for item in value["extensions"]:
            if not isinstance(item, dict) or set(item) not in (
                {"extension_id", "version", "sha256"},
                {"extension_id", "version", "sha256", "installation_id"},
            ):
                raise VolumeFenceError("workspace extension receipt is invalid")
        return value

    def _delete_volume(self, command: RuntimeVolumeDeleteCommand) -> dict[str, object]:
        """同步删除受管卷（无记录时直接返回已删除）。"""
        record = self._managed_backend.read_record(command.workspace_id)
        if record is None:
            return {"workspace_id": command.workspace_id, "volume_ref": command.volume_ref, "deleted": True}
        self._managed_backend.delete_volume(command.workspace_id, expected_volume_id=record.volume_id)
        return {
            "workspace_id": command.workspace_id,
            "volume_ref": command.volume_ref,
            "deleted": True,
        }

    async def fence_and_mount(self, spec, fencing_epoch: int) -> WorkspaceVolumeMount:
        """异步执行 fencing 并挂载卷（委托线程池执行同步实现）。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._fence_and_mount,
            spec,
            fencing_epoch,
        )

    async def release_writer(self, workspace_id: str, fencing_epoch: int) -> None:
        """异步释放写入租约（委托线程池执行同步实现）。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._release_writer,
            workspace_id,
            fencing_epoch,
        )

    async def usage(self, workspace_id: str) -> dict[str, int]:
        """异步查询卷用量（委托线程池执行同步实现）。"""
        workspace = str(UUID(workspace_id))
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._usage,
            workspace,
        )

    async def pending_usage(self, workspace_id: str) -> dict[str, int] | None:
        """异步查询待上报用量（委托线程池执行同步实现）。"""
        workspace = str(UUID(workspace_id))
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._pending_usage,
            workspace,
        )

    async def mark_usage_delivered(
        self, workspace_id: str, generation: int
    ) -> bool:
        """异步标记用量已上报（委托线程池执行同步实现）。"""
        workspace = str(UUID(workspace_id))
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            lambda: self._managed_backend.mark_usage_delivered(
                workspace, generation=generation
            ),
        )

    async def release_writer_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> None:
        """异步释放不超过最大纪元的写入租约（委托线程池执行同步实现）。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._release_writer_through,
            workspace_id,
            maximum_fencing_epoch,
        )

    async def reconcile_orphans(
        self,
        valid_writer_epochs: Mapping[str, int],
    ) -> dict[str, object]:
        """异步清理孤儿写入租约与临时目录（委托线程池执行同步实现）。"""
        if not isinstance(valid_writer_epochs, Mapping):
            raise TypeError("valid_writer_epochs must be a mapping")
        normalized: dict[str, int] = {}
        for workspace_id, fencing_epoch in valid_writer_epochs.items():
            workspace = str(UUID(str(workspace_id)))
            if workspace != workspace_id:
                raise VolumeFenceError("valid writer workspace ID is invalid")
            if (
                isinstance(fencing_epoch, bool)
                or not isinstance(fencing_epoch, int)
                or fencing_epoch < 1
            ):
                raise VolumeFenceError("valid writer fencing epoch is invalid")
            normalized[workspace] = fencing_epoch
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _VOLUME_EXECUTOR,
            self._reconcile_orphans,
            normalized,
        )

    def _fence_and_mount(self, spec, fencing_epoch: int) -> WorkspaceVolumeMount:
        """同步执行 fencing 与挂载：校验卷引用、容量与绑定，初始化用户路径。"""
        workspace_id = str(UUID(spec.resource_id))
        if fencing_epoch <= 0:
            raise VolumeFenceError("fencing epoch must be positive")
        expected_ref = f"resource-volume://{workspace_id}"
        shared_ref = f"shared-volume://{workspace_id}"
        if spec.volume.volume_ref not in {expected_ref, shared_ref}:
            raise VolumeFenceError("volume reference does not match workspace")
        if (not self._managed_backend.uses_docker_named_volumes and spec.volume.storage_mode != "node_local"):
            raise VolumeFenceError("loop ext4 storage supports node_local placement only")
        record = self._managed_backend.read_record(workspace_id)
        cache_hit = record is not None
        environment = dict(spec.environment)
        recovery = "SM_WORKSPACE_RECOVERY_LIMIT_BYTES" in environment
        try:
            geometry = ManagedVolumeGeometry(bytes_logical_limit=spec.volume.bytes_logical_limit,
                                             inodes_logical_limit=spec.volume.inodes_logical_limit)
        except ManagedVolumeContractError as error:
            raise VolumeFenceError(str(error)) from error
        if recovery:
            if (record is None or record.geometry.bytes_logical_limit > geometry.bytes_logical_limit
                    or record.geometry.inodes_logical_limit > geometry.inodes_logical_limit):
                raise VolumeFenceError("storage recovery requires an existing volume within the fenced capacity")
            # 先前缩卷可能已完成、仅容器启动失败。仍只挂载实存卷，不按过时面板容量扩卷。
            geometry = record.geometry
        if (environment.get("SM_WORKSPACE_ENVIRONMENT_MANAGED") == "1" and record is not None
                and record.geometry != geometry and self._managed_backend.uses_docker_named_volumes):
            raise VolumeFenceError("storage backend does not support an enforceable capacity change")
        try:
            attachment = self._managed_backend.attach(
                geometry=geometry,
                workspace_id=workspace_id,
                uid=spec.volume.uid,
                gid=spec.volume.gid,
                writer_epoch=fencing_epoch,
            )
        except (ManagedVolumeBackendError, ManagedVolumeContractError) as error:
            raise VolumeFenceError(str(error)) from error
        workspace_path = attachment.mount_path
        runtime_tmp = None
        try:
            if recovery:
                pass  # 恢复会话原样挂载，禁止初始化任何用户路径。
            elif attachment.docker_volume_name:
                self._managed_backend.initialize_workspace(
                    workspace_id,
                    writer_epoch=fencing_epoch,
                )
            else:
                self._prepare_user_paths(
                    workspace_path,
                    spec.volume.uid,
                    spec.volume.gid,
                )
            if not recovery:
                runtime_tmp = self._managed_backend.prepare_runtime_tmp(
                    workspace_id, writer_epoch=fencing_epoch,
                )
                if runtime_tmp is None:
                    logging.getLogger(__name__).info(
                        "Workspace runtime /tmp uses secure tmpfs fallback: restricted HOME bind unavailable"
                    )
                else:
                    expected = self._layout.control_root / "runtime-tmp" / workspace_id
                    if runtime_tmp != expected:
                        raise VolumeFenceError("workspace tmp control path differs")
                    verify_agent_alias(workspace_path, runtime_tmp)
        except BaseException:
            try:
                self._managed_backend.detach(
                    workspace_id,
                    writer_epoch=fencing_epoch,
                )
            except ManagedVolumeBackendError:
                pass
            raise
        return WorkspaceVolumeMount(
            workspace_id=workspace_id,
            volume_ref=spec.volume.volume_ref,
            host_path=str(workspace_path),
            io_device_path=attachment.loop_device,
            writer_epoch=fencing_epoch,
            docker_volume_name=attachment.docker_volume_name,
            cache_hit=cache_hit,
            runtime_tmp_path="" if runtime_tmp is None else str(runtime_tmp),
        )

    def _release_writer(self, workspace_id: str, fencing_epoch: int) -> None:
        """同步释放指定纪元的写入租约。"""
        normalized_id = str(UUID(workspace_id))
        try:
            self._managed_backend.detach(
                normalized_id,
                writer_epoch=fencing_epoch,
            )
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error

    def _usage(self, workspace_id: str) -> dict[str, int]:
        """同步查询卷用量并转换为载荷字典。"""
        try:
            usage = self._managed_backend.usage(workspace_id)
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        return self._usage_payload(usage)

    def _pending_usage(self, workspace_id: str) -> dict[str, int] | None:
        """同步查询待上报用量并转换为载荷字典。"""
        try:
            usage = self._managed_backend.pending_usage(workspace_id)
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        return None if usage is None else self._usage_payload(usage)

    @staticmethod
    def _usage_payload(usage) -> dict[str, int]:
        """将用量对象转换为载荷字典。"""
        return {
            "logical_bytes_used": usage.logical_bytes_used,
            "physical_bytes_used": usage.physical_bytes_used,
            "inodes_used": usage.inodes_used,
            "generation": usage.generation,
            "measured_at": usage.measured_at,
        }

    def _release_writer_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> None:
        """同步释放不超过最大纪元的所有写入租约。"""
        normalized_id = str(UUID(workspace_id))
        if (
            isinstance(maximum_fencing_epoch, bool)
            or not isinstance(maximum_fencing_epoch, int)
            or maximum_fencing_epoch < 1
        ):
            raise VolumeFenceError("maximum fencing epoch is invalid")
        current = self._managed_backend.current_writer(normalized_id)
        if current is None:
            return
        if current.writer_epoch > maximum_fencing_epoch:
            raise VolumeFenceError("newer volume writer cannot be released")
        try:
            self._managed_backend.detach(
                normalized_id,
                writer_epoch=current.writer_epoch,
            )
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error

    def _reconcile_orphans(
        self,
        valid_writer_epochs: Mapping[str, int],
    ) -> dict[str, object]:
        """同步清理孤儿写入租约、staging 临时目录与恢复临时目录。"""
        try:
            backend_result = self._managed_backend.reconcile(valid_writer_epochs)
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        removed_staging, recovered_swaps = self._remove_staging_temporaries()
        removed_recoveries = self._remove_recovery_temporaries()
        return {
            "released_writer_workspace_ids": (
                backend_result.released_writer_workspace_ids
            ),
            "removed_staging_directories": removed_staging,
            "recovered_swap_transactions": recovered_swaps,
            "removed_recovery_temporaries": removed_recoveries,
        }

    def _remove_staging_temporaries(self) -> tuple[int, int]:
        """清理 staging 根目录下的临时目录，返回移除数与恢复数。"""
        staging_root = self._root / ".tenon-staging"
        if not staging_root.exists():
            return 0, 0
        if staging_root.is_symlink() or not staging_root.is_dir():
            raise VolumeFenceError("workspace staging root is invalid")
        removed = 0
        recovered = 0
        for workspace in sorted(staging_root.iterdir(), key=lambda item: item.name):
            try:
                normalized = str(UUID(workspace.name))
            except (TypeError, ValueError, AttributeError) as error:
                raise VolumeFenceError(
                    "workspace staging root contains an unknown entry"
                ) from error
            if normalized != workspace.name or workspace.is_symlink() or not workspace.is_dir():
                raise VolumeFenceError("workspace staging entry is invalid")
            entries = tuple(workspace.iterdir())
            if len(entries) > 1024:
                raise VolumeFenceError("workspace staging entry exceeds hard limit")
            workspace_path = self._workspace_path(workspace.name, create=False)
            if entries and (
                not workspace_path.is_dir() or workspace_path.is_symlink()
            ):
                raise VolumeFenceError(
                    "unjournaled staging cannot be safely removed without a volume"
                )
            for temporary in entries:
                if (
                    temporary.is_symlink()
                    or not temporary.is_dir()
                    or not re.fullmatch(r"[0-9a-f]{32}\.tmp", temporary.name)
                ):
                    raise VolumeFenceError("workspace staging temporary is invalid")
                shutil.rmtree(temporary)
                removed += 1
            workspace.rmdir()
        try:
            staging_root.rmdir()
        except OSError:
            pass
        return removed, recovered

    def _remove_recovery_temporaries(self) -> int:
        """清理恢复根目录下的临时目录，返回移除数。"""
        if not self._recovery_root.exists():
            return 0
        if self._recovery_root.is_symlink() or not self._recovery_root.is_dir():
            raise VolumeFenceError("workspace recovery root is invalid")
        removed = 0
        for workspace in sorted(
            self._recovery_root.iterdir(), key=lambda item: item.name
        ):
            if workspace.name == ".locks":
                continue
            try:
                normalized = str(UUID(workspace.name))
            except (TypeError, ValueError, AttributeError) as error:
                raise VolumeFenceError(
                    "workspace recovery root contains an unknown entry"
                ) from error
            if normalized != workspace.name or workspace.is_symlink() or not workspace.is_dir():
                raise VolumeFenceError("workspace recovery entry is invalid")
            entries = tuple(workspace.iterdir())
            if len(entries) > 4096:
                raise VolumeFenceError("workspace recovery entry exceeds hard limit")
            for recovery in entries:
                if re.fullmatch(r"[0-9a-f]{32}\.tmp", recovery.name):
                    if recovery.is_symlink() or not recovery.is_dir():
                        raise VolumeFenceError(
                            "workspace recovery temporary is invalid"
                        )
                    shutil.rmtree(recovery)
                    removed += 1
                    continue
                if (
                    recovery.is_symlink()
                    or not recovery.is_dir()
                    or not re.fullmatch(r"[0-9a-f]{32}", recovery.name)
                ):
                    raise VolumeFenceError("workspace recovery point is invalid")
        return removed

    def _create_recovery_point(
        self,
        command: RuntimeRecoveryCreateCommand,
    ) -> dict[str, object]:
        """同步创建恢复点：加维护锁、断言无写入者后按后端类型分派。"""
        with self._maintenance_lock(command.workspace_id):
            self._assert_no_writer(command.workspace_id)
            if self._managed_backend.uses_docker_named_volumes:
                return self._create_named_recovery_point(command)
            try:
                with self._managed_backend.maintenance_mount(
                    command.workspace_id,
                    self._operation_id(command.idempotency_key, "recovery-create"),
                    read_only=True,
                ) as attachment:
                    return self._create_recovery_point_from_mount(
                        command,
                        attachment.mount_path,
                    )
            except ManagedVolumeBackendError as error:
                raise VolumeFenceError(str(error)) from error

    def _create_named_recovery_point(
        self,
        command: RuntimeRecoveryCreateCommand,
    ) -> dict[str, object]:
        """为 Docker 命名卷后端创建恢复点：导出卷内容到快照目录。"""
        recovery_id = hashlib.sha256(
            command.idempotency_key.encode("utf-8")
        ).hexdigest()[:32]
        recovery_dir = self._recovery_directory(
            command.workspace_id,
            recovery_id,
            create_parent=True,
        )
        manifest_path = recovery_dir / "manifest.json"
        if manifest_path.is_file():
            manifest = self._read_recovery_manifest(
                recovery_dir,
                command.workspace_id,
                command.volume_ref,
            )
            self._assert_recovery_command(manifest, command)
            return self._recovery_result(manifest)
        if recovery_dir.exists():
            raise VolumeFenceError("workspace recovery directory is incomplete")
        try:
            usage = self._managed_backend.usage(command.workspace_id)
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        if usage.logical_bytes_used > self._maximum_recovery_bytes:
            raise VolumeFenceError("workspace recovery exceeds bounded limits")
        self._require_recovery_capacity(usage.logical_bytes_used)
        temporary = recovery_dir.with_name(f"{recovery_id}.tmp")
        if temporary.exists():
            shutil.rmtree(temporary)
        temporary.mkdir(mode=0o700)
        snapshot = temporary / "snapshot"
        snapshot.mkdir(mode=0o700)
        try:
            self._managed_backend.export_to_directory(
                command.workspace_id,
                operation_id=self._operation_id(
                    command.idempotency_key,
                    "recovery-export",
                ),
                target=snapshot,
            )
            total_bytes, _files, dirty_hash = self._scan_tree(snapshot)
            self._require_recovery_capacity(total_bytes)
            manifest = {
                "schema_version": 1,
                "workspace_id": command.workspace_id,
                "recovery_ref": (
                    f"resource-recovery://{command.workspace_id}/{recovery_id}"
                ),
                "volume_ref": command.volume_ref,
                "source_template_id": command.source_template_id,
                "target_template_id": command.target_template_id,
                "source_image_digest": command.source_image_digest,
                "source_extension_digest": command.source_extension_digest,
                "source_config_schema_version": command.source_config_schema_version,
                "source_volume_schema_version": command.source_volume_schema_version,
                "idempotency_key": command.idempotency_key,
                "git_head": self._git_head(snapshot),
                "dirty_hash": dirty_hash,
                "extensions": self._extension_inventory(snapshot),
            }
            self._write_json(temporary / "manifest.json", manifest)
            os.replace(temporary, recovery_dir)
            self._fsync_directory(recovery_dir.parent)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return self._recovery_result(manifest)

    def _create_recovery_point_from_mount(
        self,
        command: RuntimeRecoveryCreateCommand,
        workspace_path: Path,
    ) -> dict[str, object]:
        """从已挂载路径创建恢复点：扫描、复制并写入 manifest。"""
        if not workspace_path.is_dir() or workspace_path.is_symlink():
            raise VolumeFenceError("workspace volume is unavailable")
        recovery_id = hashlib.sha256(
            command.idempotency_key.encode("utf-8")
        ).hexdigest()[:32]
        recovery_dir = self._recovery_directory(
            command.workspace_id,
            recovery_id,
            create_parent=True,
        )
        manifest_path = recovery_dir / "manifest.json"
        if manifest_path.is_file():
            manifest = self._read_recovery_manifest(
                recovery_dir,
                command.workspace_id,
                command.volume_ref,
            )
            self._assert_recovery_command(manifest, command)
            return self._recovery_result(manifest)
        if recovery_dir.exists():
            raise VolumeFenceError("workspace recovery directory is incomplete")
        total_bytes, _files, dirty_hash = self._scan_tree(workspace_path)
        self._require_recovery_capacity(total_bytes)
        git_head = self._git_head(workspace_path)
        extensions = self._extension_inventory(workspace_path)
        recovery_ref = f"resource-recovery://{command.workspace_id}/{recovery_id}"
        temporary = recovery_dir.with_name(f"{recovery_id}.tmp")
        if temporary.exists():
            shutil.rmtree(temporary)
        temporary.mkdir(mode=0o700)
        try:
            self._copy_tree(workspace_path, temporary / "snapshot")
            manifest = {
                "schema_version": 1,
                "workspace_id": command.workspace_id,
                "recovery_ref": recovery_ref,
                "volume_ref": command.volume_ref,
                "source_template_id": command.source_template_id,
                "target_template_id": command.target_template_id,
                "source_image_digest": command.source_image_digest,
                "source_extension_digest": command.source_extension_digest,
                "source_config_schema_version": (
                    command.source_config_schema_version
                ),
                "source_volume_schema_version": (
                    command.source_volume_schema_version
                ),
                "idempotency_key": command.idempotency_key,
                "git_head": git_head,
                "dirty_hash": dirty_hash,
                "extensions": extensions,
            }
            self._write_json(temporary / "manifest.json", manifest)
            os.replace(temporary, recovery_dir)
            self._fsync_directory(recovery_dir.parent)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return self._recovery_result(manifest)

    def _migrate_volume(
        self,
        command: RuntimeVolumeMigrateCommand,
    ) -> dict[str, object]:
        """同步执行卷迁移：校验源 schema、复制到替换卷并健康检查。"""
        with self._maintenance_lock(command.workspace_id):
            self._assert_no_writer(command.workspace_id)
            if self._managed_backend.uses_docker_named_volumes:
                return self._migrate_named_volume(command)
            recovery_dir = self._recovery_from_ref(command.recovery_ref)
            manifest = self._read_recovery_manifest(
                recovery_dir,
                command.workspace_id,
                command.volume_ref,
            )
            self._assert_recovery_command(manifest, command)
            try:
                with self._managed_backend.maintenance_mount(
                    command.workspace_id,
                    self._operation_id(command.idempotency_key, "migrate-read"),
                    read_only=True,
                ) as current:
                    current_marker = self._read_schema_marker(current.mount_path)
                    if current_marker is not None and (
                        current_marker.get("config_schema_version")
                        == command.target_config_schema_version
                        and current_marker.get("volume_schema_version")
                        == command.target_volume_schema_version
                        and current_marker.get("migration_idempotency_key")
                        == command.idempotency_key
                    ):
                        return self._migration_result(command)
                    self._assert_source_schema(
                        current_marker,
                        command.source_config_schema_version,
                        command.source_volume_schema_version,
                    )
                with self._managed_backend.replacement_mount(
                    command.workspace_id,
                    self._operation_id(command.idempotency_key, "migrate-replace"),
                ) as replacement:
                    self._copy_tree_contents(
                        recovery_dir / "snapshot",
                        replacement.mount_path,
                    )
                    self._write_schema_marker(replacement.mount_path, command)
                    self._healthcheck_staging(replacement.mount_path, command)
            except ManagedVolumeBackendError as error:
                raise VolumeFenceError(str(error)) from error
            return self._migration_result(command)

    def _migrate_named_volume(
        self,
        command: RuntimeVolumeMigrateCommand,
    ) -> dict[str, object]:
        """为 Docker 命名卷后端执行迁移：导出检查、staging 替换。"""
        recovery_dir = self._recovery_from_ref(command.recovery_ref)
        manifest = self._read_recovery_manifest(
            recovery_dir,
            command.workspace_id,
            command.volume_ref,
        )
        self._assert_recovery_command(manifest, command)
        inspection_id = hashlib.sha256(
            f"inspect:{command.idempotency_key}".encode("utf-8")
        ).hexdigest()[:32]
        inspection = recovery_dir.with_name(f"{inspection_id}.tmp")
        if inspection.exists():
            shutil.rmtree(inspection)
        inspection.mkdir(mode=0o700)
        try:
            self._managed_backend.export_to_directory(
                command.workspace_id,
                operation_id=self._operation_id(
                    command.idempotency_key,
                    "migrate-inspect",
                ),
                target=inspection,
            )
            current_marker = self._read_schema_marker(inspection)
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        finally:
            if inspection.exists():
                shutil.rmtree(inspection)
        if current_marker is not None and (
            current_marker.get("config_schema_version")
            == command.target_config_schema_version
            and current_marker.get("volume_schema_version")
            == command.target_volume_schema_version
            and current_marker.get("migration_idempotency_key")
            == command.idempotency_key
        ):
            return self._migration_result(command)
        self._assert_source_schema(
            current_marker,
            command.source_config_schema_version,
            command.source_volume_schema_version,
        )
        staging_id = hashlib.sha256(
            f"migrate:{command.idempotency_key}".encode("utf-8")
        ).hexdigest()[:32]
        staging = recovery_dir.with_name(f"{staging_id}.tmp")
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(mode=0o700)
        try:
            self._copy_tree_contents(recovery_dir / "snapshot", staging)
            self._write_schema_marker(staging, command)
            self._healthcheck_staging(staging, command)
            self._managed_backend.replace_from_directory(
                command.workspace_id,
                operation_id=self._operation_id(
                    command.idempotency_key,
                    "migrate-replace",
                ),
                source=staging,
            )
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return self._migration_result(command)

    def _restore_recovery_point(
        self,
        command: RuntimeRecoveryRestoreCommand,
    ) -> dict[str, object]:
        """同步恢复恢复点：加维护锁后按后端类型分派替换。"""
        with self._maintenance_lock(command.workspace_id):
            self._assert_no_writer(command.workspace_id)
            if self._managed_backend.uses_docker_named_volumes:
                return self._restore_named_recovery_point(command)
            recovery_dir = self._recovery_from_ref(command.recovery_ref)
            manifest = self._read_recovery_manifest(
                recovery_dir,
                command.workspace_id,
                command.volume_ref,
            )
            self._assert_recovery_command(manifest, command)
            try:
                with self._managed_backend.replacement_mount(
                    command.workspace_id,
                    self._operation_id(command.idempotency_key, "restore-replace"),
                ) as replacement:
                    self._copy_tree_contents(
                        recovery_dir / "snapshot",
                        replacement.mount_path,
                    )
            except ManagedVolumeBackendError as error:
                raise VolumeFenceError(str(error)) from error
            return {
                "workspace_id": command.workspace_id,
                "recovery_ref": command.recovery_ref,
                "volume_ref": command.volume_ref,
                "restored": True,
            }

    def _restore_named_recovery_point(
        self,
        command: RuntimeRecoveryRestoreCommand,
    ) -> dict[str, object]:
        """为 Docker 命名卷后端恢复恢复点：从快照目录替换卷内容。"""
        recovery_dir = self._recovery_from_ref(command.recovery_ref)
        manifest = self._read_recovery_manifest(
            recovery_dir,
            command.workspace_id,
            command.volume_ref,
        )
        self._assert_recovery_command(manifest, command)
        try:
            self._managed_backend.replace_from_directory(
                command.workspace_id,
                operation_id=self._operation_id(
                    command.idempotency_key,
                    "restore-replace",
                ),
                source=recovery_dir / "snapshot",
            )
        except ManagedVolumeBackendError as error:
            raise VolumeFenceError(str(error)) from error
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "restored": True,
        }

    def _delete_recovery_point(
        self,
        command: RuntimeRecoveryDeleteCommand,
    ) -> dict[str, object]:
        """同步删除恢复点：校验 manifest 身份后删除目录。"""
        with self._maintenance_lock(command.workspace_id):
            if self._managed_backend.uses_docker_named_volumes:
                self._assert_no_writer(command.workspace_id)
            else:
                workspace_path = self._workspace_path(command.workspace_id, create=False)
                if workspace_path.exists():
                    if workspace_path.is_symlink() or not workspace_path.is_dir():
                        raise VolumeFenceError("workspace volume is invalid")
                    self._assert_no_writer(command.workspace_id)
            recovery_dir = self._recovery_from_ref(command.recovery_ref)
            if recovery_dir.exists():
                manifest = self._read_recovery_manifest(
                    recovery_dir,
                    command.workspace_id,
                    command.volume_ref,
                )
                self._assert_recovery_command(manifest, command)
                shutil.rmtree(recovery_dir)
                self._fsync_directory(recovery_dir.parent)
            return {
                "workspace_id": command.workspace_id,
                "recovery_ref": command.recovery_ref,
                "volume_ref": command.volume_ref,
                "deleted": True,
            }

    def _maintenance_lock(self, workspace_id: str):
        """创建工作区级文件锁上下文管理器（flock 排他锁）。"""
        lock_root = self._recovery_root / ".locks"
        self._secure_directory(self._recovery_root)
        self._secure_directory(lock_root)
        lock_path = lock_root / f"{workspace_id}.lock"
        lock_file = lock_path.open("a+b")

        class LockedFile:
            """工作区级 flock 排他锁上下文管理器。"""

            def __enter__(self_nonlocal):
                """获取排他锁并返回锁文件。"""
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                return lock_file

            def __exit__(self_nonlocal, exc_type, exc, traceback):
                """释放锁并关闭锁文件。"""
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                lock_file.close()

        return LockedFile()

    @staticmethod
    def _operation_id(idempotency_key: str, purpose: str) -> str:
        """由幂等键与用途生成确定性操作标识（UUIDv5）。"""
        if not isinstance(idempotency_key, str) or not isinstance(purpose, str):
            raise TypeError("workspace maintenance identity is invalid")
        return str(uuid5(NAMESPACE_URL, f"tenon:{purpose}:{idempotency_key}"))

    def _assert_no_writer(self, workspace_id: str) -> None:
        """断言工作区卷当前没有写入者。"""
        normalized_workspace_id = str(UUID(workspace_id))
        if self._managed_backend.current_writer(normalized_workspace_id) is not None:
            raise VolumeFenceError(
                "workspace volume writer must be absent before maintenance"
            )

    def _recovery_directory(
        self,
        workspace_id: str,
        recovery_id: str,
        *,
        create_parent: bool,
    ) -> Path:
        """解析恢复点目录路径并校验符号链接安全性。"""
        normalized = str(UUID(workspace_id))
        if not re.fullmatch(r"[0-9a-f]{32}", recovery_id):
            raise VolumeFenceError("workspace recovery ID is invalid")
        parent = self._recovery_root / normalized
        if create_parent:
            self._secure_directory(self._recovery_root)
            self._secure_directory(parent)
        if parent.is_symlink():
            raise VolumeFenceError("workspace recovery directory cannot be a symlink")
        path = parent / recovery_id
        if path.is_symlink():
            raise VolumeFenceError("workspace recovery point cannot be a symlink")
        return path

    def _recovery_from_ref(self, recovery_ref: str) -> Path:
        """从恢复引用字符串解析恢复点目录路径。"""
        prefix = "resource-recovery://"
        if not recovery_ref.startswith(prefix):
            raise VolumeFenceError("workspace recovery reference is invalid")
        remainder = recovery_ref[len(prefix):]
        parts = remainder.split("/")
        if len(parts) != 2:
            raise VolumeFenceError("workspace recovery reference is invalid")
        return self._recovery_directory(parts[0], parts[1], create_parent=False)

    def _scan_tree(self, source: Path) -> tuple[int, int, str]:
        """扫描目录树：统计总字节、文件数并计算内容摘要（拒绝符号链接与特殊文件）。"""
        total = 0
        files = 0
        digest = hashlib.sha256()
        for root, directories, filenames in os.walk(source, followlinks=False):
            root_path = Path(root)
            for name in sorted(directories):
                path = root_path / name
                if path.is_symlink():
                    raise VolumeFenceError("workspace recovery rejects symlink directories")
            for name in sorted(filenames):
                path = root_path / name
                metadata = path.lstat()
                if stat.S_ISLNK(metadata.st_mode):
                    raise VolumeFenceError("workspace recovery rejects symlink files")
                if not stat.S_ISREG(metadata.st_mode):
                    raise VolumeFenceError("workspace recovery rejects special files")
                total += metadata.st_size
                files += 1
                if total > self._maximum_recovery_bytes or files > 1_000_000:
                    raise VolumeFenceError("workspace recovery exceeds bounded limits")
                relative = path.relative_to(source).as_posix()
                digest.update(relative.encode("utf-8"))
                digest.update(b"\0")
                digest.update(str(metadata.st_size).encode("ascii"))
                digest.update(b"\0")
                digest.update(str(metadata.st_mtime_ns).encode("ascii"))
                digest.update(b"\n")
        return total, files, f"sha256:{digest.hexdigest()}"

    def _require_recovery_capacity(self, total_bytes: int) -> None:
        """校验恢复存储空间充足（含预留空间）。"""
        self._secure_directory(self._recovery_root)
        free = shutil.disk_usage(self._recovery_root).free
        reserve = min(1024**3, max(64 * 1024**2, total_bytes // 10))
        if total_bytes + reserve > free:
            raise VolumeFenceError("workspace recovery storage is full")

    def _copy_tree(self, source: Path, target: Path) -> None:
        """复制目录树到目标位置并扫描验证。"""
        if target.exists():
            raise VolumeFenceError("workspace staging directory already exists")

        shutil.copytree(source, target, symlinks=False)
        self._scan_tree(target)

    def _copy_tree_contents(self, source: Path, target: Path) -> None:
        """将源目录内容复制到目标目录（清空后复制并校验一致）。"""
        if (
            not source.is_dir()
            or source.is_symlink()
            or not target.is_dir()
            or target.is_symlink()
        ):
            raise VolumeFenceError("workspace replacement tree is unavailable")
        existing = tuple(target.iterdir())
        if existing:
            if (
                len(existing) != 1
                or existing[0].name != "lost+found"
                or existing[0].is_symlink()
                or not existing[0].is_dir()
            ):
                raise VolumeFenceError("workspace replacement volume is not empty")
            shutil.rmtree(existing[0])
        expected = self._scan_tree(source)
        shutil.copytree(source, target, symlinks=False, dirs_exist_ok=True)
        actual = self._scan_tree(target)
        if actual != expected:
            raise VolumeFenceError("workspace replacement copy differs")
        self._fsync_directory(target)

    def _read_recovery_manifest(
        self,
        recovery_dir: Path,
        workspace_id: str,
        volume_ref: str,
    ) -> dict[str, object]:
        """读取并校验恢复点 manifest 文件的身份与字段。"""
        path = recovery_dir / "manifest.json"
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 128 * 1024:
            raise VolumeFenceError("workspace recovery manifest is unavailable")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VolumeFenceError("workspace recovery manifest is invalid") from error
        fields = {
            "schema_version",
            "workspace_id",
            "recovery_ref",
            "volume_ref",
            "source_template_id",
            "target_template_id",
            "source_image_digest",
            "source_extension_digest",
            "source_config_schema_version",
            "source_volume_schema_version",
            "idempotency_key",
            "git_head",
            "dirty_hash",
            "extensions",
        }
        if (
            not isinstance(value, dict)
            or set(value) != fields
            or value["schema_version"] != 1
            or value["workspace_id"] != workspace_id
            or value["volume_ref"] != volume_ref
            or value["recovery_ref"]
            != f"resource-recovery://{workspace_id}/{recovery_dir.name}"
        ):
            raise VolumeFenceError("workspace recovery manifest identity differs")
        return value

    @staticmethod
    def _assert_recovery_command(manifest: dict[str, object], command) -> None:
        """校验 manifest 与恢复命令的身份一致。"""
        if (
            manifest["workspace_id"] != command.workspace_id
            or manifest["volume_ref"] != command.volume_ref
            or manifest["source_template_id"] != command.source_template_id
            or manifest["target_template_id"] != command.target_template_id
            or manifest["idempotency_key"] != command.idempotency_key
        ):
            raise VolumeFenceError("workspace recovery command identity differs")

    @staticmethod
    def _recovery_result(manifest: dict[str, object]) -> dict[str, object]:
        """由 manifest 构造恢复点操作结果字典。"""
        return {
            "workspace_id": manifest["workspace_id"],
            "recovery_ref": manifest["recovery_ref"],
            "volume_ref": manifest["volume_ref"],
            "git_head": manifest["git_head"],
            "dirty_hash": manifest["dirty_hash"],
            "extensions": list(manifest["extensions"]),
        }

    @staticmethod
    def _git_head(workspace_path: Path) -> str:
        """读取工作区 project 目录的 Git HEAD 引用（解析符号引用，返回提交哈希）。"""
        git = workspace_path / "project" / ".git"
        head = git / "HEAD"
        if not head.is_file() or head.is_symlink() or head.stat().st_size > 4096:
            return ""
        value = head.read_text(encoding="utf-8").strip()
        if value.startswith("ref: "):
            reference = value[5:]
            if (
                reference.startswith("/")
                or ".." in reference.split("/")
                or not _SAFE_PATH.fullmatch(reference)
            ):
                return ""
            target = git / reference
            if not target.is_file() or target.is_symlink() or target.stat().st_size > 4096:
                return ""
            value = target.read_text(encoding="utf-8").strip()
        return value if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) else ""

    @staticmethod
    def _extension_inventory(workspace_path: Path) -> list[dict[str, str]]:
        """扫描 code-server 扩展目录，返回扩展 ID 与版本清单。"""
        root = workspace_path / "code-server" / "extensions"
        if not root.is_dir() or root.is_symlink():
            return []
        result = []
        seen = set()
        for package in sorted(root.glob("*/package.json"))[:513]:
            if len(result) >= 512 or package.is_symlink() or package.stat().st_size > 1024 * 1024:
                raise VolumeFenceError("workspace extension inventory exceeds limits")
            try:
                value = json.loads(package.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
                raise VolumeFenceError("workspace extension metadata is invalid") from error
            if not isinstance(value, dict):
                raise VolumeFenceError("workspace extension metadata is invalid")
            publisher = str(value.get("publisher") or "")
            name = str(value.get("name") or "")
            version = str(value.get("version") or "")
            extension_id = f"{publisher}.{name}"
            if (
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", extension_id)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}", version)
                or extension_id in seen
            ):
                raise VolumeFenceError("workspace extension metadata is invalid")
            seen.add(extension_id)
            result.append({"id": extension_id, "version": version})
        return result

    @staticmethod
    def _read_schema_marker(workspace_path: Path) -> dict[str, object] | None:
        """读取工作区 schema 标记文件（不存在时返回 None）。"""
        path = workspace_path / ".tenon-workspace-schema.json"
        if not path.exists():
            return None
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 16 * 1024:
            raise VolumeFenceError("workspace schema marker is invalid")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VolumeFenceError("workspace schema marker is invalid") from error
        fields = {
            "schema_version",
            "config_schema_version",
            "volume_schema_version",
            "migration_idempotency_key",
        }
        if not isinstance(value, dict) or set(value) != fields or value["schema_version"] != 1:
            raise VolumeFenceError("workspace schema marker is invalid")
        return value

    @staticmethod
    def _assert_source_schema(marker, config_version: int, volume_version: int) -> None:
        """断言当前 schema 标记与迁移源版本一致。"""
        if marker is None:
            if (config_version, volume_version) != (1, 1):
                raise VolumeFenceError("workspace source schema is unknown")
            return
        if (
            marker.get("config_schema_version") != config_version
            or marker.get("volume_schema_version") != volume_version
        ):
            raise VolumeFenceError("workspace source schema differs")

    def _write_schema_marker(
        self,
        staging: Path,
        command: RuntimeVolumeMigrateCommand,
    ) -> None:
        """写入目标 schema 标记文件（禁止降级）。"""
        if (
            command.target_config_schema_version
            < command.source_config_schema_version
            or command.target_volume_schema_version
            < command.source_volume_schema_version
        ):
            raise VolumeFenceError("workspace migration cannot downgrade schema")
        self._write_json(
            staging / ".tenon-workspace-schema.json",
            {
                "schema_version": 1,
                "config_schema_version": command.target_config_schema_version,
                "volume_schema_version": command.target_volume_schema_version,
                "migration_idempotency_key": command.idempotency_key,
            },
        )

    @staticmethod
    def _healthcheck_staging(
        staging: Path,
        command: RuntimeVolumeMigrateCommand,
    ) -> None:
        """对迁移 staging 目录执行健康检查（目录结构与 schema 标记）。"""
        for relative in ("project", "home", "code-server"):
            path = staging / relative
            if not path.is_dir() or path.is_symlink():
                raise VolumeFenceError("workspace migrated volume healthcheck failed")
        marker = WorkspaceVolumeController._read_schema_marker(staging)
        if (
            marker is None
            or marker["config_schema_version"]
            != command.target_config_schema_version
            or marker["volume_schema_version"]
            != command.target_volume_schema_version
        ):
            raise VolumeFenceError("workspace migrated schema healthcheck failed")

    @staticmethod
    def _migration_result(
        command: RuntimeVolumeMigrateCommand,
    ) -> dict[str, object]:
        """由迁移命令构造迁移结果字典。"""
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "target_config_schema_version": command.target_config_schema_version,
            "target_volume_schema_version": command.target_volume_schema_version,
            "healthcheck_passed": True,
        }

    @staticmethod
    def _write_json(path: Path, value: dict[str, object]) -> None:
        """原子写入 JSON 文件（临时文件 + replace + fsync）。"""
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            flags |= os.O_NOFOLLOW
        except AttributeError:
            pass
        descriptor = os.open(temporary, flags, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            WorkspaceVolumeController._chmod_no_follow(path, 0o600)
            WorkspaceVolumeController._fsync_directory(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _secure_directory(path: Path) -> None:
        """确保安全目录存在（拒绝符号链接，设置 0700 权限）。"""
        if path.is_symlink():
            raise VolumeFenceError("workspace maintenance directory cannot be a symlink")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink() or not path.is_dir():
            raise VolumeFenceError("workspace maintenance directory is invalid")
        WorkspaceVolumeController._chmod_no_follow(path, 0o700)

    @staticmethod
    def _chmod_no_follow(path: Path, mode: int) -> None:
        """不跟随符号链接地修改文件权限。"""
        if path.is_symlink():
            raise VolumeFenceError("workspace maintenance path cannot be a symlink")
        try:
            os.chmod(path, mode, follow_symlinks=False)
        except NotImplementedError:
            if path.is_symlink():
                raise VolumeFenceError(
                    "workspace maintenance path cannot be a symlink"
                )
            os.chmod(path, mode)

    def _workspace_path(self, workspace_id: str, *, create: bool) -> Path:
        """解析工作区卷路径（可选创建，拒绝符号链接）。"""
        if self._root.is_symlink():
            raise VolumeFenceError("workspace volume root cannot be a symlink")
        if create:
            self._root.mkdir(parents=True, exist_ok=True, mode=0o710)
        path = self._root / workspace_id
        if path.is_symlink():
            raise VolumeFenceError("workspace volume cannot be a symlink")
        if create:
            path.mkdir(mode=0o710, exist_ok=True)
        return path

    def _prepare_user_paths(self, root: Path, uid: int, gid: int) -> None:
        """初始化工作区用户路径目录并设置属主。"""
        paths = (
            root / "project",
            root / "home",
            root / "code-server",
            root / "code-server" / "config",
            root / "code-server" / "user-data",
            root / "code-server" / "extensions",
        )
        for path in paths:
            if path.is_symlink():
                raise VolumeFenceError("workspace user path cannot be a symlink")
            path.mkdir(mode=0o700, exist_ok=True)
            self._ownership(path, uid, gid)

    @staticmethod
    def _apply_ownership(path: Path, uid: int, gid: int) -> None:
        """设置路径属主（不跟随符号链接）。"""
        os.chown(path, uid, gid, follow_symlinks=False)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        """对目录执行 fsync 确保持久化。"""
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
