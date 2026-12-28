from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from .test_agent_runtime import (
    WORKSPACE_ID,
    runtime_spec_payload,
)


class FakeManagedVolumeBackend:
    uses_docker_named_volumes = False

    def __init__(self, layout) -> None:
        self.layout = layout
        self.attachments = {}
        self.attach_calls = []
        self.detach_calls = []
        self.fail_attach = False
        self.delivered_generation = 0

    def attach(self, *, geometry, workspace_id, uid, gid, writer_epoch):
        from workspace_runtime_agent.managed_volume_backend import (
            ManagedVolumeAttachment,
            ManagedVolumeBackendError,
        )

        self.attach_calls.append((geometry, workspace_id, uid, gid, writer_epoch))
        if self.fail_attach:
            raise ManagedVolumeBackendError("managed volume attach failed")
        current = self.attachments.get(workspace_id)
        if current is not None and current.writer_epoch > writer_epoch:
            raise ManagedVolumeBackendError("managed volume writer is stale")
        mount_path = self.layout.mount_path(workspace_id)
        mount_path.mkdir(parents=True, exist_ok=True)
        attachment = ManagedVolumeAttachment(
            workspace_id=workspace_id,
            volume_id="123e4567-e89b-12d3-a456-426614174002",
            mount_path=mount_path,
            loop_device="/dev/loop7",
            writer_epoch=writer_epoch,
        )
        self.attachments[workspace_id] = attachment
        return attachment

    def detach(self, workspace_id, *, writer_epoch):
        from workspace_runtime_agent.managed_volume_backend import (
            ManagedVolumeBackendError,
        )

        current = self.attachments.get(workspace_id)
        if current is None:
            return
        if current.writer_epoch > writer_epoch:
            raise ManagedVolumeBackendError("managed volume has a newer writer")
        if current.writer_epoch < writer_epoch:
            raise ManagedVolumeBackendError("managed volume writer differs")
        self.detach_calls.append((workspace_id, writer_epoch))
        self.attachments.pop(workspace_id)

    def prepare_runtime_tmp(self, workspace_id, *, writer_epoch):
        return None

    def current_writer(self, workspace_id):
        return self.attachments.get(workspace_id)

    def read_record(self, workspace_id):
        return None

    def reconcile(self, expected_writers):
        from workspace_runtime_agent.managed_volume_backend import (
            ManagedVolumeReconcileResult,
        )

        released = []
        verified = []
        for workspace_id, attachment in tuple(self.attachments.items()):
            if expected_writers.get(workspace_id) == attachment.writer_epoch:
                verified.append(workspace_id)
            else:
                self.attachments.pop(workspace_id)
                released.append(workspace_id)
        return ManagedVolumeReconcileResult(tuple(released), tuple(verified))

    def usage(self, workspace_id):
        from workspace_runtime_agent.managed_volume_backend import ManagedVolumeUsage

        return ManagedVolumeUsage(
            schema_version=1,
            workspace_id=workspace_id,
            volume_id="123e4567-e89b-12d3-a456-426614174002",
            logical_bytes_used=1234,
            physical_bytes_used=4096,
            inodes_used=17,
            generation=2,
            measured_at=1_752_355_200,
            delivered_generation=self.delivered_generation,
        )

    def pending_usage(self, workspace_id):
        usage = self.usage(workspace_id)
        return usage if usage.pending else None

    def mark_usage_delivered(self, workspace_id, *, generation):
        del workspace_id
        if generation != 2 or self.delivered_generation == generation:
            return False
        self.delivered_generation = generation
        return True

    @contextmanager
    def maintenance_mount(self, workspace_id, operation_id, *, read_only=False):
        from workspace_runtime_agent.managed_volume_backend import (
            ManagedVolumeAttachment,
            ManagedVolumeBackendError,
        )

        del operation_id, read_only
        if workspace_id in self.attachments:
            raise ManagedVolumeBackendError(
                "managed volume writer must be absent for maintenance"
            )
        mount_path = self.layout.mount_path(workspace_id)
        if not mount_path.is_dir():
            raise ManagedVolumeBackendError("managed volume is unavailable")
        yield ManagedVolumeAttachment(
            workspace_id=workspace_id,
            volume_id="123e4567-e89b-12d3-a456-426614174002",
            mount_path=mount_path,
            loop_device="/dev/loop7",
            writer_epoch=0,
        )

    @contextmanager
    def replacement_mount(self, workspace_id, operation_id, *, geometry=None):
        from workspace_runtime_agent.managed_volume_backend import (
            ManagedVolumeAttachment,
            ManagedVolumeBackendError,
        )

        import shutil

        del geometry
        if workspace_id in self.attachments:
            raise ManagedVolumeBackendError(
                "managed volume writer must be absent for replacement"
            )
        current_path = self.layout.mount_path(workspace_id)
        mount_path = self.layout.maintenance_path(operation_id) / "replacement"
        mount_path.mkdir(parents=True)
        attachment = ManagedVolumeAttachment(
            workspace_id=workspace_id,
            volume_id="123e4567-e89b-12d3-a456-426614174099",
            mount_path=mount_path,
            loop_device="/dev/loop8",
            writer_epoch=0,
        )
        try:
            yield attachment
        except BaseException:
            shutil.rmtree(mount_path.parent)
            raise
        if current_path.exists():
            shutil.rmtree(current_path)
        os.replace(mount_path, current_path)
        mount_path.parent.rmdir()


def managed_layout(data_root: Path):
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout

    return ManagedVolumeLayout.from_data_root(data_root)


def volume_controller(
    data_root: Path,
    *,
    maximum_recovery_bytes: int = 32 * 1024**2,
):
    from workspace_runtime_agent.volumes import WorkspaceVolumeController

    layout = managed_layout(data_root)
    backend = FakeManagedVolumeBackend(layout)
    controller = WorkspaceVolumeController(
        layout=layout,
        managed_backend=backend,
        maximum_recovery_bytes=maximum_recovery_bytes,
        ownership_applier=lambda path, uid, gid: None,
    )
    return controller, layout, backend


def parse_spec():
    from workspace_runtime_contracts import parse_runtime_spec

    return parse_runtime_spec(runtime_spec_payload())


@pytest.mark.asyncio
async def test_volume_delete_is_idempotent_when_record_is_already_absent(tmp_path):
    from workspace_runtime_contracts import (
        parse_runtime_volume_command,
    )
    from .test_gateway_management import volume_command

    controller, _layout, _backend = volume_controller(tmp_path / "runtime")
    command = parse_runtime_volume_command(
        volume_command("delete"),
        operation="delete",
    )

    assert await controller.delete_volume(command) == {
        "workspace_id": command.workspace_id,
        "volume_ref": command.volume_ref,
        "deleted": True,
    }


@pytest.mark.asyncio
async def test_volume_writer_epoch_is_durable_monotonic_and_user_paths_are_scoped(
    tmp_path,
):
    from workspace_runtime_agent.volumes import VolumeFenceError

    controller, layout, backend = volume_controller(tmp_path / "runtime")
    root = layout.mount_root
    spec = parse_spec()

    first = await controller.fence_and_mount(spec, 7)
    repeated = await controller.fence_and_mount(spec, 7)

    assert first == repeated
    assert first.host_path == str(root / WORKSPACE_ID)
    assert first.io_device_path == "/dev/loop7"
    assert {item.name for item in (root / WORKSPACE_ID).iterdir()} >= {
        "project",
        "home",
        "code-server",
    }
    assert not (root / WORKSPACE_ID / ".runtime-writer.json").exists()
    geometry = backend.attach_calls[-1][0]
    assert geometry.bytes_logical_limit == spec.volume.bytes_logical_limit
    assert geometry.inodes_logical_limit == spec.volume.inodes_logical_limit

    with pytest.raises(VolumeFenceError, match="stale"):
        await controller.fence_and_mount(spec, 6)

    second = await controller.fence_and_mount(spec, 8)
    assert second.writer_epoch == 8
    with pytest.raises(VolumeFenceError, match="newer"):
        await controller.release_writer(WORKSPACE_ID, 7)
    assert backend.current_writer(WORKSPACE_ID).writer_epoch == 8

    await controller.release_writer(WORKSPACE_ID, 8)
    await controller.release_writer(WORKSPACE_ID, 8)
    assert backend.current_writer(WORKSPACE_ID) is None


@pytest.mark.asyncio
async def test_volume_usage_exposes_exact_accounting_contract_and_acknowledges_delivery(
    tmp_path,
):
    controller, _layout, backend = volume_controller(tmp_path / "runtime")

    expected = {
        "logical_bytes_used": 1234,
        "physical_bytes_used": 4096,
        "inodes_used": 17,
        "generation": 2,
        "measured_at": 1_752_355_200,
    }
    assert await controller.usage(WORKSPACE_ID) == expected
    assert await controller.pending_usage(WORKSPACE_ID) == expected
    assert await controller.mark_usage_delivered(WORKSPACE_ID, 2) is True
    assert await controller.mark_usage_delivered(WORKSPACE_ID, 2) is False
    assert backend.delivered_generation == 2
    assert await controller.pending_usage(WORKSPACE_ID) is None

@pytest.mark.asyncio
async def test_volume_backend_failure_never_grants_writer_epoch(tmp_path):
    controller, _layout, backend = volume_controller(tmp_path / "runtime")
    backend.fail_attach = True

    with pytest.raises(RuntimeError, match="attach"):
        await controller.fence_and_mount(parse_spec(), 7)

    assert backend.current_writer(WORKSPACE_ID) is None


@pytest.mark.asyncio
async def test_volume_recovery_migration_and_restore_use_bounded_atomic_directories(
    tmp_path,
):
    from workspace_runtime_contracts import (
        parse_runtime_volume_command,
    )
    from .test_gateway_management import volume_command
    controller, layout, _backend = volume_controller(tmp_path / "runtime")
    root = layout.mount_root
    recovery_root = layout.control_root / "recoveries"
    workspace_id = "123e4567-e89b-12d3-a456-426614174020"
    workspace = root / workspace_id
    (workspace / "project" / ".git" / "refs" / "heads").mkdir(parents=True)
    (workspace / "project" / ".git" / "HEAD").write_text(
        "ref: refs/heads/main\n",
        encoding="utf-8",
    )
    (workspace / "project" / ".git" / "refs" / "heads" / "main").write_text(
        "a" * 40 + "\n",
        encoding="utf-8",
    )
    (workspace / "project" / "train.py").write_text("print('v1')\n", encoding="utf-8")
    extension = workspace / "code-server" / "extensions" / "ms-python.python-1"
    extension.mkdir(parents=True)
    (extension / "package.json").write_text(
        json.dumps({
            "publisher": "ms-python",
            "name": "python",
            "version": "2026.1.0",
        }),
        encoding="utf-8",
    )
    (workspace / "home").mkdir()
    recovery_command = parse_runtime_volume_command(
        volume_command("recovery.create"),
        operation="recovery.create",
    )
    recovery = await controller.create_recovery_point(recovery_command)
    assert await controller.create_recovery_point(recovery_command) == recovery
    assert recovery["git_head"] == "a" * 40
    assert recovery["extensions"] == [
        {"id": "ms-python.python", "version": "2026.1.0"}
    ]
    assert recovery["dirty_hash"].startswith("sha256:")
    assert recovery["recovery_ref"].startswith(
        f"resource-recovery://{workspace_id}/"
    )

    migrate_value = volume_command("migrate")
    migrate_value["recovery_ref"] = recovery["recovery_ref"]
    migrated = await controller.migrate_volume(
        parse_runtime_volume_command(
            migrate_value,
            operation="migrate",
        )
    )
    assert migrated["healthcheck_passed"] is True
    assert await controller.migrate_volume(
        parse_runtime_volume_command(
            migrate_value,
            operation="migrate",
        )
    ) == migrated
    marker = json.loads(
        (workspace / ".tenon-workspace-schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert marker["config_schema_version"] == 2
    assert marker["volume_schema_version"] == 3
    assert (workspace / "project" / "train.py").read_text() == "print('v1')\n"

    (workspace / "project" / "train.py").write_text(
        "print('corrupt')\n",
        encoding="utf-8",
    )
    restore_value = volume_command("recovery.restore")
    restore_value["recovery_ref"] = recovery["recovery_ref"]
    restored = await controller.restore_recovery_point(
        parse_runtime_volume_command(
            restore_value,
            operation="recovery.restore",
        )
    )
    assert restored["restored"] is True
    assert await controller.restore_recovery_point(
        parse_runtime_volume_command(
            restore_value,
            operation="recovery.restore",
        )
    ) == restored
    assert (workspace / "project" / "train.py").read_text() == "print('v1')\n"

    delete_value = volume_command("recovery.delete")
    delete_value["recovery_ref"] = recovery["recovery_ref"]
    deleted = await controller.delete_recovery_point(
        parse_runtime_volume_command(
            delete_value,
            operation="recovery.delete",
        )
    )
    assert deleted == {
        "workspace_id": workspace_id,
        "recovery_ref": recovery["recovery_ref"],
        "volume_ref": f"resource-volume://{workspace_id}",
        "deleted": True,
    }
    assert await controller.delete_recovery_point(
        parse_runtime_volume_command(
            delete_value,
            operation="recovery.delete",
        )
    ) == deleted
    assert not any(
        path.name == recovery["recovery_ref"].rsplit("/", 1)[-1]
        for path in recovery_root.rglob("*")
    )

    assert not any(path.name.endswith(".tmp") for path in tmp_path.rglob("*"))
    assert not any("corrupt" in path.name for path in tmp_path.rglob("*"))


@pytest.mark.asyncio
async def test_volume_recovery_rejects_symlink_and_active_writer(tmp_path):
    from workspace_runtime_contracts import (
        parse_runtime_volume_command,
    )
    from .test_gateway_management import volume_command
    from workspace_runtime_agent.volumes import VolumeFenceError

    controller, layout, backend = volume_controller(tmp_path / "runtime")
    root = layout.mount_root
    workspace_id = "123e4567-e89b-12d3-a456-426614174020"
    workspace = root / workspace_id
    (workspace / "project").mkdir(parents=True)
    (workspace / "home").mkdir()
    (workspace / "code-server").mkdir()
    (workspace / "project" / "escape").symlink_to(tmp_path)
    command = parse_runtime_volume_command(
        volume_command("recovery.create"),
        operation="recovery.create",
    )

    with pytest.raises(VolumeFenceError, match="symlink"):
        await controller.create_recovery_point(command)

    (workspace / "project" / "escape").unlink()
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeAttachment

    backend.attachments[workspace_id] = ManagedVolumeAttachment(
        workspace_id=workspace_id,
        volume_id="123e4567-e89b-12d3-a456-426614174002",
        mount_path=workspace,
        loop_device="/dev/loop7",
        writer_epoch=7,
    )
    with pytest.raises(VolumeFenceError, match="writer"):
        await controller.create_recovery_point(command)


@pytest.mark.asyncio
async def test_volume_startup_reconcile_releases_orphan_writer_and_temporary_directories(
    tmp_path,
):
    from workspace_runtime_agent.managed_volume_backend import ManagedVolumeAttachment

    controller, layout, backend = volume_controller(tmp_path / "runtime")
    root = layout.mount_root
    recovery_root = layout.control_root / "recoveries"
    valid_workspace = WORKSPACE_ID
    orphan_workspace = "123e4567-e89b-12d3-a456-426614174029"
    for workspace_id, epoch in ((valid_workspace, 7), (orphan_workspace, 8)):
        workspace = root / workspace_id
        workspace.mkdir(parents=True)
        backend.attachments[workspace_id] = ManagedVolumeAttachment(
            workspace_id=workspace_id,
            volume_id="123e4567-e89b-12d3-a456-426614174002",
            mount_path=workspace,
            loop_device="/dev/loop7",
            writer_epoch=epoch,
        )
    staging = (
        root
        / ".tenon-staging"
        / orphan_workspace
        / (("c" * 32) + ".tmp")
    )
    staging.mkdir(parents=True)
    (staging / "partial").write_text("partial", encoding="utf-8")
    recovery_parent = recovery_root / orphan_workspace
    recovery_parent.mkdir(parents=True)
    complete = recovery_parent / ("a" * 32)
    complete.mkdir()
    (complete / "manifest.json").write_text("{}", encoding="utf-8")
    temporary = recovery_parent / (("b" * 32) + ".tmp")
    temporary.mkdir()

    result = await controller.reconcile_orphans({valid_workspace: 7})

    assert result == {
        "released_writer_workspace_ids": (orphan_workspace,),
        "removed_staging_directories": 1,
        "recovered_swap_transactions": 0,
        "removed_recovery_temporaries": 1,
    }
    assert backend.current_writer(valid_workspace).writer_epoch == 7
    assert backend.current_writer(orphan_workspace) is None
    assert not staging.exists()
    assert complete.is_dir()
    assert not temporary.exists()


@pytest.mark.asyncio
async def test_volume_startup_reconcile_preserves_unjournaled_staging_when_volume_is_missing(
    tmp_path,
):
    from workspace_runtime_agent.volumes import VolumeFenceError

    controller, layout, _backend = volume_controller(tmp_path / "runtime")
    root = layout.mount_root
    transaction_root = root / ".tenon-staging" / WORKSPACE_ID
    staging = transaction_root / (("a" * 32) + ".tmp")
    staging.mkdir(parents=True)
    (staging / "only-copy.txt").write_text("must survive", encoding="utf-8")
    with pytest.raises(VolumeFenceError, match="cannot be safely removed"):
        await controller.reconcile_orphans({})

    assert (staging / "only-copy.txt").read_text(encoding="utf-8") == "must survive"
