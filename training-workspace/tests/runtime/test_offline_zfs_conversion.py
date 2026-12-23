"""Offline migration transaction tests; native ZFS operations are injected.

The test adapter simulates mount state using directory renames under tmp_path.
The actual source copy, content/metadata verification, journal and pointer
switch/recovery are the production implementations.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from workspace_runtime_agent.managed_volume_backend import (
    ManagedVolumeBackendError, _atomic_json, _copy_managed_tree,
)
from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout, ManagedVolumeRecord
from workspace_runtime_agent.offline_volume_conversion import assert_no_unfinished_conversion
from workspace_runtime_agent.offline_zfs_conversion import OfflineZfsVolumeConverter, verify_migration_trees


@pytest.fixture(autouse=True)
def _synthetic_linux_xattr_api(monkeypatch):
    # macOS host Python lacks Linux os.listxattr. The production verifier
    # executes in a Linux helper and fails closed without the interface.
    if not callable(getattr(os,"listxattr",None)):
        monkeypatch.setattr(os,"listxattr",lambda _path,follow_symlinks=False: [],raising=False)
        monkeypatch.setattr(os,"getxattr",lambda _path, _name,follow_symlinks=False: b"",raising=False)


def _fixture(tmp_path):
    wid, vid = str(uuid4()), str(uuid4())
    layout = ManagedVolumeLayout.from_data_root(tmp_path / "host")
    state = layout.state_path(wid)
    for path in (layout.image_root, state, layout.control_root, layout.mount_root):
        path.mkdir(parents=True)
    root = tmp_path / "candidate-datasets"
    root.mkdir()
    old = ManagedVolumeRecord.from_json(dict(schema_version=2, format_version="managed-volume.v1",
       workspace_id=wid, volume_id=vid, image_name=f"{vid}.img", mount_name=wid,
       bytes_logical_limit=32*1024**2, inodes_logical_limit=2048, uid=os.getuid(), gid=os.getgid(),
       writer_epoch=0, loop_device="", read_only=False, state="formatted", updated_at=1))
    _atomic_json(state / "volume.json", old.to_json(), mode=0o600)
    source = tmp_path / "named-source"
    source.mkdir()
    (source / "secret-test-data").write_bytes(b"synthetic-training-checkpoint")
    os.chmod(source / "secret-test-data", 0o640)
    os.link(source / "secret-test-data", source / "hardlink")
    (source / "relative-link").symlink_to("secret-test-data")

    class Manager:
        def __init__(self):
            self.records = {}
            self.modes = {}
            self.delete_calls = []
            self.foreign = set()
            self.fail_create = False
        def _path(self, record):
            return root / record.volume_id
        def exists(self, record):
            if record.volume_id in self.foreign:
                raise ManagedVolumeBackendError("foreign marker")
            present = record.volume_id in self.records
            if present and self.records[record.volume_id] != record:
                raise ManagedVolumeBackendError("candidate identity differs")
            return present
        def create(self, record):
            if self.fail_create:
                raise ManagedVolumeBackendError("not enough ZFS capacity")
            assert record.storage_backend == "zfs_dataset"
            assert not self.exists(record)
            self._path(record).mkdir()
            self.records[record.volume_id] = record
        def inspect(self, record):
            if not self.exists(record):
                raise ManagedVolumeBackendError("candidate missing")
            return {"mounted":record.volume_id in self.modes,
                    "refquota":record.bytes_logical_limit,"refreservation":record.bytes_logical_limit}
        def attach(self, record, *, read_only=False):
            assert self.exists(record) and record.volume_id not in self.modes
            path = layout.mount_path(wid)
            if path.exists():
                assert not tuple(path.iterdir())
                path.rmdir()
            self._path(record).rename(path)
            self.modes[record.volume_id] = read_only
            return path
        def verify(self, record, *, read_only=False):
            assert self.modes[record.volume_id] is read_only
            return self.inspect(record)
        def detach(self, record):
            assert self.exists(record)
            if record.volume_id in self.modes:
                del self.modes[record.volume_id]
                layout.mount_path(wid).rename(self._path(record))
                layout.mount_path(wid).mkdir()
        def delete(self, record):
            assert record.storage_backend == "zfs_dataset"
            assert self.exists(record) and record.volume_id not in self.modes
            self.delete_calls.append(record.volume_id)
            # Synthetic temp directory only. Production manager's destroy is
            # exact nonrecursive and refuses descendants/snapshots/foreign ids.
            shutil.rmtree(self._path(record))
            del self.records[record.volume_id]

    manager = Manager()

    class Copier:
        fail_copy = False
        fail_verify = False
        source_attached = False
        def assert_offline(self): pass
        def assert_source(self, record):
            assert record.volume_id == old.volume_id
            if self.source_attached:
                raise ManagedVolumeBackendError("source has an attachment")
            assert (source/"secret-test-data").read_bytes() == b"synthetic-training-checkpoint"
        def copy(self, record, target):
            self.assert_source(record)
            assert next(iter(manager.modes.values())) is False
            if self.fail_copy:
                (target/"partial").write_text("partial")
                raise ManagedVolumeBackendError("copy interrupted")
            return _copy_managed_tree(source, target, geometry=record.geometry)
        def verify(self, record, target):
            self.assert_source(record)
            assert next(iter(manager.modes.values())) is True
            if self.fail_verify:
                raise ManagedVolumeBackendError("verification interrupted")
            return verify_migration_trees(source, target, record.geometry)
    copier = Copier()
    return OfflineZfsVolumeConverter(layout,copier,manager),old,source,manager,copier


def test_copy_switch_finalize_keeps_named_source_and_preserves_data(tmp_path):
    converter,old,source,manager,_copier=_fixture(tmp_path)
    wid=old.workspace_id
    assert converter.prepare_all()=={wid:"switched"}
    candidate=converter._records()[0]
    assert candidate.storage_backend=="zfs_dataset" and candidate.volume_id!=old.volume_id
    assert manager.inspect(candidate)["mounted"] is False
    target=manager._path(candidate)
    assert (target/"secret-test-data").read_bytes()==(source/"secret-test-data").read_bytes()
    assert (target/"hardlink").stat().st_ino==(target/"secret-test-data").stat().st_ino
    assert os.readlink(target/"relative-link")=="secret-test-data"
    assert (target/"secret-test-data").stat().st_mode & 0o777==0o640
    with pytest.raises(ManagedVolumeBackendError,match="finalize or rollback"):
        assert_no_unfinished_conversion(converter.layout.control_root)
    assert converter.finalize_all()=={wid:"finalized"}
    assert_no_unfinished_conversion(converter.layout.control_root)
    assert not manager.delete_calls
    assert source.is_dir()
    with pytest.raises(ManagedVolumeBackendError,match="stale named source"):
        converter.rollback_all()


def test_interrupt_copy_retry_reclaims_only_journal_owned_candidate(tmp_path):
    converter,old,source,manager,copier=_fixture(tmp_path)
    copier.fail_copy=True
    with pytest.raises(ManagedVolumeBackendError,match="copy interrupted"):
        converter.prepare_all()
    assert converter._records()[0].volume_id==old.volume_id
    assert not manager.modes
    candidate_id=converter._journal(old.workspace_id)["candidate"]["volume_id"]
    assert candidate_id in manager.records
    copier.fail_copy=False
    assert converter.prepare_all()=={old.workspace_id:"switched"}
    assert manager.delete_calls==[candidate_id]
    assert converter._records()[0].volume_id==candidate_id
    assert source.is_dir()


def test_record_switch_interruption_replays_same_candidate_and_rollback_keeps_both(tmp_path):
    converter,old,source,manager,_copier=_fixture(tmp_path)
    assert converter.prepare_all()=={old.workspace_id:"switched"}
    candidate=converter._records()[0]
    journal=converter._journal(old.workspace_id)
    converter._write(old.workspace_id,{**journal,"stage":"verified"})
    assert converter.prepare_all()=={old.workspace_id:"switched"}
    assert converter._records()[0].volume_id==candidate.volume_id
    assert converter.rollback_all()=={old.workspace_id:"rolled_back"}
    assert converter._records()[0].volume_id==old.volume_id
    assert manager._path(candidate).is_dir() and source.is_dir()
    assert_no_unfinished_conversion(converter.layout.control_root)
    assert not manager.delete_calls


def test_tampered_candidate_prevents_finalize_and_restore(tmp_path):
    converter,old,source,manager,_copier=_fixture(tmp_path)
    converter.prepare_all()
    candidate=converter._records()[0]
    (manager._path(candidate)/"secret-test-data").write_bytes(b"unexpected candidate write")
    with pytest.raises(ManagedVolumeBackendError,match="differs"):
        converter.finalize_all()
    with pytest.raises(ManagedVolumeBackendError,match="differs"):
        converter.rollback_all()
    assert converter._records()[0].volume_id==candidate.volume_id
    assert source.is_dir()
    assert not manager.delete_calls


def test_foreign_candidate_marker_never_adopted_or_destroyed(tmp_path):
    converter,old,source,manager,copier=_fixture(tmp_path)
    manager.fail_create=True
    with pytest.raises(ManagedVolumeBackendError,match="capacity"):
        converter.prepare_all()
    candidate_id=converter._journal(old.workspace_id)["candidate"]["volume_id"]
    manager.fail_create=False
    manager.foreign.add(candidate_id)
    with pytest.raises(ManagedVolumeBackendError,match="foreign"):
        converter.prepare_all()
    assert not manager.delete_calls and converter._records()[0].volume_id==old.volume_id
    assert source.is_dir()


def test_ext4_or_active_named_source_fails_before_candidate_creation(tmp_path):
    converter,old,source,manager,copier=_fixture(tmp_path)
    converter.layout.image_path(old.volume_id).write_bytes(b"ext4 legacy")
    with pytest.raises(ManagedVolumeBackendError,match="stopped named"):
        converter.prepare_all()
    assert not manager.records and converter._journal(old.workspace_id) is None
    converter.layout.image_path(old.volume_id).unlink()
    copier.source_attached=True
    with pytest.raises(ManagedVolumeBackendError,match="attachment"):
        converter.prepare_all()
    assert not manager.records and source.is_dir()


def test_readonly_verification_detects_xattr_loss_where_supported(tmp_path,monkeypatch):
    converter,old,source,manager,_copier=_fixture(tmp_path)
    attr="user.tenon.test"
    # The actual helper's Linux API is covered by native TrueNAS validation;
    # for synthetic adapter tests on macOS return a deterministic XAttr map.
    # Compare the production hash logic against a deliberate loss.
    lost = False
    def names(path,follow_symlinks=False):
        path=Path(path)
        if path.name=="secret-test-data" and (path.is_relative_to(source) or not lost):
            return [attr]
        return []
    def value(path,name,follow_symlinks=False):
        assert name==attr
        return b"synthetic-xattr"
    monkeypatch.setattr(os,"listxattr",names,raising=False)
    monkeypatch.setattr(os,"getxattr",value,raising=False)
    converter.prepare_all()
    lost=True
    with pytest.raises(ManagedVolumeBackendError,match="extended attributes differ"):
        converter.finalize_all()
