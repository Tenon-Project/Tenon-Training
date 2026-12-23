"""Offline, journaled named Docker volume -> native per-workspace ZFS Dataset.

Only a stopped Runtime Agent's node-local physical record is switched. Panel's
logical resource and volume references remain unchanged. The exact old named
volume is never removed, and the candidate dataset is never recursively removed.
Normal Agent startup is blocked while any conversion journal is unfinished.
"""
from __future__ import annotations

import hashlib
import json
import os
import errno
import re
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .managed_volume_backend import ManagedVolumeBackendError, _atomic_json, _secure_directory, _tree_inventory
from .managed_volume_contracts import ManagedVolumeGeometry, ManagedVolumeLayout, ManagedVolumeRecord
from .offline_volume_conversion import NamedVolumeCopier, OfflineVolumeConverter

_BACKEND = "zfs_dataset"
_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_FINAL = frozenset({"finalized", "rolled_back"})
_STAGES = frozenset({"copying", "verified", "switched", *_FINAL})


def _attrs(root: Path, paths: tuple[str, ...]) -> dict[str, tuple[tuple[str, str], ...]]:
    """Hash extended attributes (including POSIX ACL if exposed) without leaks.

    No attribute values become journal or stdout data. A permission or read
    failure fails verification; unsupported filesystem XAttr APIs represent an
    empty set only when they return the explicit ENOTSUP/EOPNOTSUPP signal.
    """
    if not callable(getattr(os, "listxattr", None)) or not callable(getattr(os, "getxattr", None)):
        raise ManagedVolumeBackendError("offline ZFS verification requires Linux extended-attribute support")
    values = {}
    size = 0
    for relative in paths:
        path = root / relative
        try:
            names = sorted(os.listxattr(path, follow_symlinks=False))
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise ManagedVolumeBackendError("offline migration extended-attribute read failed") from exc
            names = []
        if len(names) > 1024:
            raise ManagedVolumeBackendError("offline migration extended-attribute count exceeds bound")
        pairs = []
        for name in names:
            try:
                raw = os.getxattr(path, name, follow_symlinks=False)
            except OSError as exc:
                raise ManagedVolumeBackendError("offline migration extended-attribute read failed") from exc
            size += len(raw) + len(name)
            if size > 64 * 1024 * 1024:
                raise ManagedVolumeBackendError("offline migration extended-attribute inventory exceeds bound")
            pairs.append((name, hashlib.sha256(raw).hexdigest()))
        if pairs:
            values[relative] = tuple(pairs)
    return values


def verify_migration_trees(source: Path, target: Path, geometry: ManagedVolumeGeometry) -> str:
    """Compare content, ownership, modes/times, symbolic/hard links and XAttrs."""
    kwargs = dict(maximum_bytes=geometry.bytes_logical_limit,
                  maximum_inodes=geometry.inodes_logical_limit, manifest=True)
    _, expected = _tree_inventory(source, **kwargs)
    _, actual = _tree_inventory(target, **kwargs)
    if expected != actual:
        raise ManagedVolumeBackendError("offline ZFS candidate differs from named source")
    paths = tuple(sorted(expected))
    expected_attrs = _attrs(source, paths)
    actual_attrs = _attrs(target, paths)
    if expected_attrs != actual_attrs:
        raise ManagedVolumeBackendError("offline ZFS candidate extended attributes differ")
    encoded = json.dumps({"tree": expected, "xattrs": expected_attrs}, sort_keys=True,
                         ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class ZfsNamedVolumeCopier(NamedVolumeCopier):
    """Compare both source and candidate from a distinct read-only helper."""
    def verify(self, old: ManagedVolumeRecord, target: Path) -> str:
        self.assert_source(old)
        if (not target.is_absolute() or "," in str(target)
                or any(ch.isspace() for ch in str(target)) or target.is_symlink()):
            raise ManagedVolumeBackendError("offline migration target path is invalid")
        script = (
            "from pathlib import Path; from workspace_runtime_agent.offline_zfs_conversion import verify_migration_trees; "
            "from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeGeometry; "
            f"print(verify_migration_trees(Path('/source'),Path('/target'),ManagedVolumeGeometry({old.bytes_logical_limit},{old.inodes_logical_limit})))"
        )
        result = self.runner.run((self.docker, "run", "--rm", "--pull=never", "--network=none",
            "--read-only", "--cap-drop=ALL", "--cap-add=DAC_OVERRIDE",
            "--security-opt=no-new-privileges:true",
            "--mount", f"type=volume,src={self.manager.name(old)},dst=/source,readonly,volume-nocopy",
            "--mount", f"type=bind,src={target},dst=/target,readonly",
            self.image, "python3", "-c", script), timeout=120)
        digest = result.stdout.strip()
        self.assert_source(old)
        if result.returncode or _DIGEST.fullmatch(digest) is None:
            raise ManagedVolumeBackendError("offline ZFS readonly verification failed; both copies preserved")
        return digest


def _backend(record):
    return getattr(record, "storage_backend", "") or ""


def _detached(record):
    return (record.state == "formatted" and record.writer_epoch == 0
            and not record.loop_device and not record.read_only)


def _same_record(left, right):
    # Physical identity, geometry and epoch must remain exact; recording wall
    # time is not a user-data or ownership change.
    a, b = left.to_json(), right.to_json()
    a.pop("updated_at", None)
    b.pop("updated_at", None)
    return a == b


class OfflineZfsVolumeConverter(OfflineVolumeConverter):
    """Prepare/switch/verify/finalize as one offline transaction per workspace.

    The manager is a host-only ZfsDatasetManager or its constrained Unix client.
    It may only create/mount/delete the exact record-owned child dataset.
    """
    def __init__(self, layout: ManagedVolumeLayout, copier: ZfsNamedVolumeCopier, manager):
        self.layout = layout
        self.copier = copier
        self.manager = manager
        self.root = layout.control_root / "named-to-zfs"
        _secure_directory(self.root)

    def _journal(self, workspace_id):
        raw = super()._journal(workspace_id)
        if raw is None:
            return None
        stage = raw.get("stage")
        if (raw.get("schema_version") != 1 or raw.get("workspace_id") != workspace_id
                or stage not in _STAGES or set(raw) - {"schema_version", "workspace_id", "stage",
                    "original", "candidate", "manifest_sha256", "finalized_at"}):
            raise ManagedVolumeBackendError("offline ZFS migration journal is invalid")
        try:
            original = ManagedVolumeRecord.from_json(raw["original"])
            candidate = ManagedVolumeRecord.from_json(raw["candidate"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ManagedVolumeBackendError("offline ZFS migration journal record is invalid") from exc
        if (original.workspace_id != workspace_id or candidate.workspace_id != workspace_id
                or original.volume_id == candidate.volume_id or _backend(candidate) != _BACKEND
                or _backend(original) not in ("", "named", "docker_named", "legacy")
                or not _detached(original) or not _detached(candidate)
                or candidate.geometry != original.geometry
                or candidate.uid != original.uid or candidate.gid != original.gid):
            raise ManagedVolumeBackendError("offline ZFS migration journal identity differs")
        if stage in {"verified", "switched", "finalized"} and not _DIGEST.fullmatch(str(raw.get("manifest_sha256", ""))):
            raise ManagedVolumeBackendError("offline ZFS migration journal has no verified manifest")
        return raw

    def _require_named_source(self, old):
        image_path = self.layout.image_path(old.volume_id)
        if (not _detached(old) or _backend(old) not in ("", "named", "docker_named", "legacy")
                or image_path.exists() or image_path.is_symlink()):
            raise ManagedVolumeBackendError("offline ZFS conversion only accepts stopped named volumes")
        for filename in ("replacement.json", "zfs-resize.json"):
            replacement = self.layout.state_path(old.workspace_id) / filename
            if replacement.exists() or replacement.is_symlink():
                raise ManagedVolumeBackendError("offline source has an unfinished resize journal")
        self.copier.assert_source(old)

    def _inspect_detached(self, candidate):
        state = self.manager.inspect(candidate)
        if not isinstance(state, dict) or state.get("mounted") is not False:
            raise ManagedVolumeBackendError("offline ZFS candidate is not safely detached")
        return state

    def _record_map(self):
        result = {r.workspace_id:r for r in self._records()}
        for path in self.root.glob("*.json"):
            if path.stem not in result:
                raise ManagedVolumeBackendError("offline ZFS journal has no matching physical record")
            self._journal(path.stem)
        return result

    def _start_candidate(self, previous):
        # Deterministic journal identity precedes any physical create. If this
        # exact candidate already exists from interrupted copying, reclaim only
        # the owned child after manager checks marker and absence of descendants.
        if self.manager.exists(previous):
            state = self.manager.inspect(previous)
            if state.get("mounted") is True:
                self.manager.detach(previous)
            self._inspect_detached(previous)
            self.manager.delete(previous)
        self.manager.create(previous)
        self._inspect_detached(previous)

    def _verify(self, old, candidate, expected_digest=None):
        self._require_named_source(old)
        self._inspect_detached(candidate)
        try:
            target = self.manager.attach(candidate, read_only=True)
            if target != self.layout.mount_path(candidate.workspace_id):
                raise ManagedVolumeBackendError("offline ZFS candidate mount path differs")
            # Independent host check and helper RO mount guard the same dataset.
            self.manager.verify(candidate, read_only=True)
            digest = self.copier.verify(old, target)
            if not _DIGEST.fullmatch(str(digest)):
                raise ManagedVolumeBackendError("offline ZFS candidate manifest is invalid")
            if expected_digest is not None and digest != expected_digest:
                raise ManagedVolumeBackendError("offline ZFS candidate changed since copy; both copies preserved")
        finally:
            # A crashed helper should not leave a writable or mounted candidate.
            state = self.manager.inspect(candidate)
            if state.get("mounted") is True:
                self.manager.detach(candidate)
        self._inspect_detached(candidate)
        return digest

    def prepare_one(self, current):
        wid = current.workspace_id
        journal = self._journal(wid)
        if journal is None and _backend(current) == _BACKEND:
            if not _detached(current):
                raise ManagedVolumeBackendError("native ZFS record is not stopped")
            self._inspect_detached(current)
            return "already_native"
        if journal is None:
            self._require_named_source(current)
            new_id = str(uuid4())
            candidate = replace(current, volume_id=new_id, image_name=f"{new_id}.img",
                                storage_backend=_BACKEND, updated_at=int(time.time()))
            journal = {"schema_version":1, "workspace_id":wid, "stage":"copying",
                       "original":current.to_json(), "candidate":candidate.to_json()}
            self._write(wid,journal)
        old = ManagedVolumeRecord.from_json(journal["original"])
        candidate = ManagedVolumeRecord.from_json(journal["candidate"])
        stage = journal["stage"]
        if stage == "rolled_back":
            raise ManagedVolumeBackendError("offline ZFS migration rolled back; review retained candidate/journal before new conversion")
        if stage == "finalized":
            if not _same_record(current,candidate):
                raise ManagedVolumeBackendError("finalized ZFS record differs; never restore stale named source")
            # Finalized workspace may have subsequently changed valid contents.
            self._inspect_detached(current)
            return "finalized"
        if not _same_record(current,old) and not (stage in ("verified","switched") and _same_record(current,candidate)):
            raise ManagedVolumeBackendError("offline ZFS current record does not match its transaction")
        self._require_named_source(old)
        if stage == "copying":
            self._start_candidate(candidate)
            try:
                target = self.manager.attach(candidate, read_only=False)
                if target != self.layout.mount_path(wid):
                    raise ManagedVolumeBackendError("offline ZFS writable mount path differs")
                self.manager.verify(candidate, read_only=False)
                first_digest = self.copier.copy(old, target)
                if not _DIGEST.fullmatch(str(first_digest)):
                    raise ManagedVolumeBackendError("offline ZFS copy result invalid")
            finally:
                state = self.manager.inspect(candidate)
                if state.get("mounted") is True:
                    self.manager.detach(candidate)
            self._inspect_detached(candidate)
            # Re-mount the target readonly and re-read source after the copy.
            # The digest includes XAttrs, unlike the old ext4 block-copy hash.
            digest = self._verify(old,candidate)
            journal = {**journal, "stage":"verified", "manifest_sha256":digest}
            self._write(wid,journal)
        # Resume after record switch but before journal fsync by verifying exact
        # immutable source/candidate pair again, then replay the same record.
        self._verify(old,candidate,journal["manifest_sha256"])
        _atomic_json(self._record_path(wid),candidate.to_json(),mode=0o600)
        self._write(wid,{**journal,"stage":"switched"})
        return "switched"

    def prepare_all(self):
        self.copier.assert_offline()
        records = self._record_map()
        # Reject ext4/foreign/in-use sources before starting any new candidate.
        for wid,current in records.items():
            journal=self._journal(wid)
            if journal is None:
                if _backend(current) != _BACKEND:
                    self._require_named_source(current)
                else:
                    self._inspect_detached(current)
            elif journal["stage"] not in _FINAL:
                self._require_named_source(ManagedVolumeRecord.from_json(journal["original"]))
        return {wid:self.prepare_one(record) for wid,record in records.items()}

    def finalize_all(self):
        self.copier.assert_offline()
        records=self._record_map()
        pending=[]
        for wid,current in records.items():
            journal=self._journal(wid)
            if journal is None:
                if _backend(current) != _BACKEND:
                    raise ManagedVolumeBackendError("every named source must be verified and switched before finalize")
                self._inspect_detached(current)
                continue
            if journal["stage"] not in ("switched","finalized"):
                raise ManagedVolumeBackendError("offline ZFS migration requires prepare before finalize")
            candidate=ManagedVolumeRecord.from_json(journal["candidate"])
            if not _same_record(current,candidate):
                raise ManagedVolumeBackendError("offline ZFS candidate record changed before finalize")
            if journal["stage"]=="switched":
                old=ManagedVolumeRecord.from_json(journal["original"])
                self._verify(old,candidate,journal["manifest_sha256"])
                pending.append((wid,journal))
            else:
                self._inspect_detached(candidate)
        # All data has been checked before the first commit stamp. A partial
        # stamp after interruption requires resume-finalize, never rollback.
        for wid,journal in pending:
            self._write(wid,{**journal,"stage":"finalized","finalized_at":int(time.time())})
        return {wid:"finalized" if self._journal(wid) else "already_native" for wid in records}

    def rollback_all(self):
        self.copier.assert_offline()
        records=self._record_map()
        journals={wid:self._journal(wid) for wid in records}
        if any(j and j["stage"]=="finalized" for j in journals.values()):
            raise ManagedVolumeBackendError("finalized ZFS migration cannot restore a potentially stale named source")
        pending=[]
        for wid,journal in journals.items():
            if not journal or journal["stage"]=="rolled_back":
                continue
            old=ManagedVolumeRecord.from_json(journal["original"])
            candidate=ManagedVolumeRecord.from_json(journal["candidate"])
            if not _same_record(records[wid],old) and not (
                    journal["stage"] in ("verified","switched") and _same_record(records[wid],candidate)):
                raise ManagedVolumeBackendError("offline ZFS rollback record differs")
            self._require_named_source(old)
            if journal["stage"] in ("verified","switched"):
                self._verify(old,candidate,journal["manifest_sha256"])
            elif self.manager.exists(candidate):
                # An interrupted unverified candidate is retained detached for
                # inspection; only its journal-owned exact dataset is touched.
                state=self.manager.inspect(candidate)
                if state.get("mounted") is True:
                    self.manager.detach(candidate)
                self._inspect_detached(candidate)
            pending.append((wid,journal,old))
        for wid,journal,old in pending:
            _atomic_json(self._record_path(wid),old.to_json(),mode=0o600)
            self._write(wid,{**journal,"stage":"rolled_back"})
        return {wid:"rolled_back" for wid,_,_ in pending}
