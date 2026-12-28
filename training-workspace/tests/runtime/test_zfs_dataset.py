"""Native ZFS contract tests: fixed host path, property ownership and crash-safe quota."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError, _atomic_json
from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeGeometry, ManagedVolumeLayout, ManagedVolumeRecord
from workspace_runtime_agent.zfs_dataset import ZfsDatasetManager, ZfsManagedVolumeBackend, _dispatch

MIB = 1024**2


def record(size=64*MIB):
    wid, vid = str(uuid4()), str(uuid4())
    return ManagedVolumeRecord.from_json(dict(schema_version=2, format_version="managed-volume.v1",
        workspace_id=wid, volume_id=vid, image_name=f"{vid}.img", mount_name=wid,
        bytes_logical_limit=size, inodes_logical_limit=4096, uid=os.getuid(), gid=os.getgid(),
        writer_epoch=0, loop_device="", read_only=False, state="formatted", updated_at=1,
        storage_backend="zfs_dataset"))


class FakeZfs:
    def __init__(self, root, *, altroot="-"):
        self.root = root
        self.altroot = altroot
        self.parent = "pool/workspace"
        self.datasets = {self.parent: {"type": "filesystem", "canmount": "off", "mountpoint": "none",
            "mounted": "no", "org.tenon:workspace-root": "1"}}
        self.sources = {}
        self.mounts = {}
        self.dataset_modes = {}
        self.snapshots = []
        self.calls = []
        self.fail_once = None

    def result(self, output="", code=0):
        return SimpleNamespace(stdout=output, stderr="", returncode=code)

    def __call__(self, exe, args):
        self.calls.append((exe, args))
        if exe.endswith("zpool"):
            assert args == ("get", "-Hp", "-o", "value", "altroot", "pool")
            return self.result(self.altroot+"\n")
        if exe.endswith("findmnt"):
            path = args[-1]
            if path not in self.mounts:
                return self.result(code=1)
            dataset, ro = self.mounts[path]
            return self.result(f"{dataset} {path} zfs {'ro' if ro else 'rw'},nosuid,nodev\n")
        action, *rest = args
        dataset = rest[-1]
        if action == "get":
            props = rest[-2].split(",")
            if dataset not in self.datasets:
                return self.result(code=1)
            data = self.datasets[dataset]
            return self.result("".join(f"{p}\t{data[p]}\t{self.sources.get((dataset,p),'local')}\n" for p in props))
        if action == "list":
            if dataset not in self.datasets:
                return self.result(code=1)
            names = [n for n in self.datasets if n == dataset or n.startswith(dataset+"/")]
            names += [n for n in self.snapshots if n.startswith(dataset+"@")]
            return self.result("\n".join(names)+"\n")
        if action == "create":
            if dataset in self.datasets:
                return self.result(code=1)
            data = {"type":"filesystem", "mounted":"no", "referenced":"196608", "logicalreferenced":"65536"}
            for i, param in enumerate(rest):
                if param == "-o":
                    k,v = rest[i+1].split("=",1)
                    if k == "mountpoint" and self.altroot != "-":
                        v = self.altroot+v
                    data[k] = v
            self.datasets[dataset] = data
        elif action == "set":
            k,v = rest[0].split("=",1)
            if self.fail_once == k:
                self.fail_once = None
                return self.result(code=1)
            self.datasets[dataset][k] = v
        elif action == "mount":
            d = self.datasets[dataset]
            self.mounts[d["mountpoint"]] = (dataset, "ro" in rest)
            if dataset in self.dataset_modes:
                os.chmod(d["mountpoint"], self.dataset_modes[dataset])
            d["mounted"] = "yes"
        elif action == "unmount":
            d = self.datasets[dataset]
            self.dataset_modes[dataset] = Path(d["mountpoint"]).stat().st_mode & 0o777
            self.mounts.pop(d["mountpoint"])
            d["mounted"] = "no"
        elif action == "destroy":
            assert len(rest)==1
            del self.datasets[dataset]
        else:
            raise AssertionError(args)
        return self.result()


def fixture(tmp_path, *, altroot=False):
    root = tmp_path.resolve()/"data"
    root.mkdir()
    zfs = FakeZfs(root, altroot=str(tmp_path.resolve()) if altroot else "-")
    m = ZfsDatasetManager(zfs.parent, root, runner=zfs)
    m._no_foreign_mounts = lambda *args, **kwargs: None
    return root,zfs,m


def test_native_create_attach_verify_detach_and_destroy(tmp_path):
    root,zfs,m = fixture(tmp_path)
    r = record()
    assert not m.exists(r)
    m.create(r); m.create(r)
    dataset = f"{zfs.parent}/ws-{r.volume_id}"
    assert m.exists(r)
    assert zfs.datasets[dataset]["refquota"] == str(64*MIB)
    mount = m.attach(r)
    assert mount == root/"workspaces"/r.workspace_id
    assert m.verify(r)["initialized"]
    os.chmod(mount,0o750)
    m.detach(r); m.attach(r)
    assert mount.stat().st_mode & 0o777 == 0o750
    m.detach(r); m.attach(r,read_only=True)
    assert m.verify(r,read_only=True)["referenced"]==196608
    with pytest.raises(ManagedVolumeBackendError):
        m.delete(r)
    m.detach(r); m.delete(r); m.delete(r)
    assert dataset not in zfs.datasets


def test_altroot_and_wrong_parent_mountpoint_fail_closed(tmp_path):
    root,zfs,m=fixture(tmp_path,altroot=True)
    r=record(); m.create(r)
    args=next(args for exe,args in zfs.calls if args[0]=="create")
    assert "mountpoint=/data/workspaces/"+r.workspace_id in args
    d=zfs.datasets[f"{zfs.parent}/ws-{r.volume_id}"]
    d["mountpoint"]="/wrong/path"
    with pytest.raises(ManagedVolumeBackendError,match="mountpoint"):
        m.inspect(r)
    with pytest.raises(ManagedVolumeBackendError):
        ZfsDatasetManager("pool;evil/root",root,runner=zfs)
    with pytest.raises(ManagedVolumeBackendError):
        m.exists(replace(r, storage_backend="legacy"))
    with pytest.raises(ManagedVolumeBackendError):
        m.exists(replace(r,volume_id="../bad"))


def test_foreign_marker_and_snapshot_block_mutations(tmp_path):
    _,zfs,m=fixture(tmp_path); r=record(); m.create(r)
    name=f"{zfs.parent}/ws-{r.volume_id}"
    zfs.sources[(name,"org.tenon:workspace-id")]="inherited from pool"
    with pytest.raises(ManagedVolumeBackendError):
        m.delete(r)
    zfs.sources.clear()
    zfs.snapshots.append(name+"@retained")
    with pytest.raises(ManagedVolumeBackendError,match="snapshots"):
        m.delete(r)
    with pytest.raises(ManagedVolumeBackendError,match="snapshots"):
        m.resize(r,32*MIB)
    assert name in zfs.datasets
    with pytest.raises(ManagedVolumeBackendError):
        _dispatch(m,{"action":"destroy","record":r.to_json()})


def test_legacy_volume_sheds_reservation_only_on_verified_writable_attach(tmp_path):
    _, zfs, manager = fixture(tmp_path)
    r = record()
    manager.create(r)
    name = f"{zfs.parent}/ws-{r.volume_id}"
    props = zfs.datasets[name]
    props["refreservation"] = str(32*MIB)
    with pytest.raises(ManagedVolumeBackendError):
        manager.attach(r)
    assert props["refreservation"] == str(32*MIB)
    props["refreservation"] = props["refquota"]
    manager.inspect(r)
    assert props["refreservation"] == str(64*MIB)
    manager.attach(r)
    assert props["refreservation"] == "none"
    assert props["refquota"] == str(64*MIB)
    manager.detach(r)
    props["refreservation"] = "0"
    zfs.sources[(name, "refreservation")] = "default"
    assert manager.inspect(r)["refreservation"] == 0


def test_refquota_order_and_overage(tmp_path):
    _,zfs,m=fixture(tmp_path); r=record(); m.create(r)
    name=f"{zfs.parent}/ws-{r.volume_id}"
    zfs.datasets[name]["referenced"]=str(35*MIB)
    with pytest.raises(ManagedVolumeBackendError,match="exceeds"):
        m.resize(r,32*MIB)
    assert zfs.datasets[name]["refreservation"] == "none"
    zfs.datasets[name]["referenced"]=str(8*MIB)
    m.resize(r,32*MIB)
    assert [args[1].split("=")[0] for _,args in zfs.calls if args[0]=="set"] == ["refquota"]
    m.resize(replace(r,bytes_logical_limit=32*MIB),64*MIB)
    assert zfs.datasets[name]["refreservation"] == "none"
    assert zfs.datasets[name]["refquota"] == str(64*MIB)


def test_shrink_failure_restores_and_crash_rehydrates(tmp_path):
    root,zfs,m=fixture(tmp_path); r=record(); m.create(r)
    layout=ManagedVolumeLayout.from_data_root(root)
    backend=ZfsManagedVolumeBackend(layout=layout,manager=m)
    layout.state_path(r.workspace_id).mkdir()
    backend._write_record(r)
    name=f"{zfs.parent}/ws-{r.volume_id}"
    zfs.fail_once="refquota"
    with pytest.raises(ManagedVolumeBackendError):
        backend._resize_unlocked(r,ManagedVolumeGeometry(32*MIB,2048))
    assert zfs.datasets[name]["refquota"] == str(64*MIB)
    assert zfs.datasets[name]["refreservation"] == "none"
    assert not backend._resize_journal(r.workspace_id).exists()
    # Crash after the first set and before publishing a new record.
    zfs.datasets[name]["refreservation"]=str(32*MIB)
    _atomic_json(backend._resize_journal(r.workspace_id),{"volume_id":r.volume_id,"old":64*MIB,"target":32*MIB},mode=0o600)
    backend._restore_resize(r)
    assert zfs.datasets[name]["refreservation"] == "none"
    assert not backend._resize_journal(r.workspace_id).exists()
    updated=backend._resize_unlocked(r,ManagedVolumeGeometry(32*MIB,2048))
    assert updated.storage_backend=="zfs_dataset" and updated.volume_id==r.volume_id
    assert zfs.datasets[name]["refquota"] == str(32*MIB)
    assert zfs.datasets[name]["refreservation"] == "none"


def test_native_backend_lifecycle_and_replacement(tmp_path):
    root,zfs,m=fixture(tmp_path)
    layout=ManagedVolumeLayout.from_data_root(root)
    backend=ZfsManagedVolumeBackend(layout=layout,manager=m)
    wid=str(uuid4()); g=ManagedVolumeGeometry(64*MIB,4096)
    a=backend.attach(geometry=g,workspace_id=wid,uid=os.getuid(),gid=os.getgid(),writer_epoch=1)
    assert backend.read_record(wid).storage_backend=="zfs_dataset"
    backend.detach(wid,writer_epoch=1)
    with backend.maintenance_mount(wid,str(uuid4()),read_only=True) as old:
        assert old.volume_id==a.volume_id
    with backend.replacement_mount(wid,str(uuid4())) as candidate:
        assert candidate.volume_id!=a.volume_id
    assert backend.read_record(wid).volume_id==candidate.volume_id
    assert f"{zfs.parent}/ws-{a.volume_id}" not in zfs.datasets
    backend.delete_volume(wid,expected_volume_id=candidate.volume_id)


def test_client_arguments_and_legacy_record_shape(tmp_path):
    root,zfs,m=fixture(tmp_path); r=record()
    with pytest.raises(ManagedVolumeBackendError):
        _dispatch(m,{"action":"set","record":r.to_json(),"property":"mountpoint=/etc"})
    with pytest.raises(ManagedVolumeBackendError):
        _dispatch(m,{"action":"resize","record":r.to_json(),"new_bytes":True,"restore":False})
    legacy=replace(r,storage_backend="legacy")
    assert "storage_backend" not in legacy.to_json()
    assert ManagedVolumeRecord.from_json(r.to_json()).storage_backend=="zfs_dataset"


def test_zombie_mountinfo_einval_only_when_namespace_proven_dead(tmp_path, monkeypatch):
    import errno
    from workspace_runtime_agent.zfs_dataset import ZfsDatasetManager
    root,zfs,m=fixture(tmp_path)
    proc=tmp_path/"proc"; process=proc/"123"; (process/"ns").mkdir(parents=True)
    (process/"mountinfo").write_text("")
    def state(value, start="42"):
        (process/"stat").write_text("123 (name with ) spaces) "+value+" "+" ".join(["0"]*18+[start])+"\n")
    state("Z")
    original=Path.read_text
    err=errno.EINVAL
    def read(path,*args,**kwargs):
        if path==process/"mountinfo":
            raise OSError(err,"mountinfo unavailable")
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,"read_text",read)
    scan=lambda: ZfsDatasetManager._no_foreign_mounts(m,"pool/workspace/ws-test",root,allow_expected=False,proc_root=proc)
    scan()
    state("S")
    with pytest.raises(ManagedVolumeBackendError,match="namespaces"):
        scan()
    state("Z")
    (process/"ns/mnt").symlink_to("mnt:[123]")
    with pytest.raises(ManagedVolumeBackendError,match="namespaces"):
        scan()
    (process/"ns/mnt").unlink()
    err=errno.EACCES
    with pytest.raises(ManagedVolumeBackendError,match="namespaces"):
        scan()


def test_mount_namespace_scan_rejects_foreign_mount(tmp_path):
    root,zfs,m=fixture(tmp_path)
    proc=tmp_path/"proc"; process=proc/"123"; process.mkdir(parents=True)
    (process/"mountinfo").write_text("12 1 0:22 / /foreign rw - zfs pool/workspace/ws-test rw\n")
    with pytest.raises(ManagedVolumeBackendError,match="foreign"):
        ZfsDatasetManager._no_foreign_mounts(m,"pool/workspace/ws-test",root,allow_expected=True,proc_root=proc)



def _mount_scope_fixture(tmp_path, monkeypatch, keys, lines=None):
    from collections import Counter
    from workspace_runtime_agent import zfs_dataset
    root, _, manager = fixture(tmp_path)
    proc = tmp_path / "proc"
    proc.mkdir()
    lines = lines or {}
    for pid in keys:
        process = proc / pid
        process.mkdir()
        (process / "mountinfo").write_text(lines.get(pid, ""))
    opens, closes, reads = Counter(), Counter(), Counter()
    original = Path.read_text

    def open_scope(process):
        pid = process.name
        opens[pid] += 1
        key = keys[pid]
        if callable(key):
            key = key(opens[pid])
        if key is None:
            return None
        return SimpleNamespace(key=key, close=lambda: closes.update([pid]))

    def read(path, *args, **kwargs):
        if path.name == "mountinfo":
            reads[path.parent.name] += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(zfs_dataset, "_open_mount_scope", open_scope)
    monkeypatch.setattr(Path, "read_text", read)
    # proc enumeration order is irrelevant in production; fix deterministic
    # order here to simulate representative/member identity races.
    original_iterdir = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda p: iter(sorted(original_iterdir(p))) if p == proc else original_iterdir(p))
    def scan():
        return ZfsDatasetManager._no_foreign_mounts(manager, "pool/workspace/ws-test", root,
            allow_expected=True, proc_root=proc)
    return scan, reads, opens, closes, root


def test_mount_scope_shared_namespace_and_root_scans_once(tmp_path, monkeypatch):
    same = (1, 11, 2, 21, 31)
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":same, "102":same, "103":same, "104":same})
    scan()
    assert reads == {"104":1}
    assert opens == closes


def test_mount_scope_same_namespace_distinct_bind_root_not_deduplicated(tmp_path, monkeypatch):
    # Same namespace and root device/inode but different root mount ID.
    # The second chroot sees a foreign workspace bind that must not be hidden.
    first=(1, 11, 2, 21, 31); alias=(1, 11, 2, 21, 32)
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":first, "102":alias}, {"102":"12 1 0:22 / /foreign rw - zfs pool/workspace/ws-test rw\n"})
    with pytest.raises(ManagedVolumeBackendError, match="foreign"):
        scan()
    assert reads == {"101":1,"102":1}
    assert opens == closes


def test_mount_scope_representative_changes_before_read_falls_back_individual(tmp_path, monkeypatch):
    same=(1, 11, 2, 21, 31); changed=(1, 12, 2, 21, 31)
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":same,"102":lambda n:same if n==1 else changed},
        {"101":"12 1 0:22 / /foreign rw - zfs pool/workspace/ws-test rw\n"})
    with pytest.raises(ManagedVolumeBackendError, match="foreign"):
        scan()
    assert reads["101"] == 1 and opens == closes


def test_mount_scope_representative_changes_after_read_falls_back(tmp_path, monkeypatch):
    same=(1, 11, 2, 21, 31); changed=(1, 12, 2, 21, 31)
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":same,"102":lambda n:same if n<=2 else changed},
        {"101":"12 1 0:22 / /foreign rw - zfs pool/workspace/ws-test rw\n"})
    with pytest.raises(ManagedVolumeBackendError, match="foreign"):
        scan()
    assert reads == {"102":1,"101":1} and opens == closes


def test_mount_scope_member_changes_after_dedup_scans_member(tmp_path, monkeypatch):
    same=(1, 11, 2, 21, 31); changed_root=(1, 11, 2, 27, 31)
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":lambda n:same if n==1 else changed_root,"102":same},
        {"101":"12 1 0:22 / /foreign rw - zfs pool/workspace/ws-test rw\n"})
    with pytest.raises(ManagedVolumeBackendError, match="foreign"):
        scan()
    assert reads == {"101":1,"102":1} and opens == closes


def test_mount_scope_unknown_identity_still_reads_and_rejects_foreign(tmp_path, monkeypatch):
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":None}, {"101":"12 1 0:22 / /foreign rw - zfs pool/workspace/ws-test rw\n"})
    with pytest.raises(ManagedVolumeBackendError, match="foreign"):
        scan()
    assert reads == {"101":1}


def test_mount_scope_pin_cap_falls_back_without_skipping_tasks(tmp_path, monkeypatch):
    from workspace_runtime_agent import zfs_dataset
    key1=(1, 11, 2, 21, 31); key2=(1, 12, 2, 21, 31)
    monkeypatch.setattr(zfs_dataset,"_MAX_PINNED_MOUNT_SCOPES",1)
    scan, reads, opens, closes, root = _mount_scope_fixture(tmp_path, monkeypatch,
        {"101":key1,"102":key2,"103":key1})
    scan()
    assert reads == {"102":1,"103":1} and opens==closes


def test_mount_scope_identity_requires_root_mount_id_and_closes_failed_handles(tmp_path, monkeypatch):
    from workspace_runtime_agent import zfs_dataset
    process=tmp_path/"123"
    handles=iter([101,102,103,104]); closed=[]
    # Patch only the module's OS view; pytest and other threads retain real descriptors.
    monkeypatch.setattr(zfs_dataset,"os",SimpleNamespace(
        O_PATH=0x200000, O_RDONLY=os.O_RDONLY, O_CLOEXEC=os.O_CLOEXEC,
        O_DIRECTORY=os.O_DIRECTORY, open=lambda *a,**kw:next(handles),
        close=closed.append, fstat=lambda fd:SimpleNamespace(st_dev=1,st_ino=fd)))
    fdinfo=["pos:\t0\n"]
    monkeypatch.setattr(zfs_dataset,"Path",lambda _:SimpleNamespace(read_text=lambda **kw:fdinfo[0]))
    assert zfs_dataset._open_mount_scope(process) is None
    assert closed == [102,101]
    fdinfo[0]="pos:\t0\nmnt_id:\t78\n"
    scope=zfs_dataset._open_mount_scope(process)
    assert scope.key==(1,103,1,104,78)
    scope.close()
    assert closed==[102,101,104,103]

def test_empty_never_initialized_quarantine_delete_is_guarded(tmp_path):
    root,zfs,m=fixture(tmp_path)
    r=replace(record(),state="quarantined")
    layout=ManagedVolumeLayout.from_data_root(root)
    backend=ZfsManagedVolumeBackend(layout=layout,manager=m)
    layout.state_path(r.workspace_id).mkdir()
    backend._write_record(r)
    m.create(r)
    name=f"{zfs.parent}/ws-{r.volume_id}"
    with pytest.raises(ManagedVolumeBackendError):
        backend.delete_volume(r.workspace_id,expected_volume_id=str(uuid4()))
    zfs.datasets[name]["org.tenon:initialized"]="1"
    with pytest.raises(ManagedVolumeBackendError):
        backend.delete_volume(r.workspace_id,expected_volume_id=r.volume_id)
    zfs.datasets[name]["org.tenon:initialized"]="0"
    zfs.snapshots.append(name+"@foreign")
    with pytest.raises(ManagedVolumeBackendError):
        backend.delete_volume(r.workspace_id,expected_volume_id=r.volume_id)
    zfs.snapshots.clear()
    zfs.datasets[name]["mounted"]="yes"
    with pytest.raises(ManagedVolumeBackendError):
        backend.delete_volume(r.workspace_id,expected_volume_id=r.volume_id)
    zfs.datasets[name]["mounted"]="no"
    backend.delete_volume(r.workspace_id,expected_volume_id=r.volume_id)
    assert name not in zfs.datasets and backend.read_record(r.workspace_id) is None


def test_quarantine_nonempty_root_and_foreign_mount_not_deleted(tmp_path):
    root,zfs,m=fixture(tmp_path)
    r=replace(record(),state="quarantined")
    m.create(r)
    name=f"{zfs.parent}/ws-{r.volume_id}"
    path=root/"workspaces"/r.workspace_id
    def nonempty(exe,args):
        result=zfs(exe,args)
        if args[0]=="mount" and result.returncode==0:
            (path/"file").write_text("unexpected user data")
        return result
    m.runner=nonempty
    with pytest.raises(ManagedVolumeBackendError,match="contains data"):
        m.delete(r)
    assert name in zfs.datasets and zfs.datasets[name]["mounted"]=="no"
    (path/"file").unlink()
    m.runner=zfs
    def foreign(*args,**kwargs):
        raise ManagedVolumeBackendError("foreign mount")
    m._no_foreign_mounts=foreign
    with pytest.raises(ManagedVolumeBackendError,match="foreign"):
        m.delete(r)
    assert name in zfs.datasets


def test_fenced_retry_rehydrates_only_vacant_uninitialized_quarantine(tmp_path):
    root,zfs,m=fixture(tmp_path)
    r=replace(record(),state="quarantined")
    layout=ManagedVolumeLayout.from_data_root(root)
    backend=ZfsManagedVolumeBackend(layout=layout,manager=m)
    layout.state_path(r.workspace_id).mkdir()
    backend._write_record(r)
    m.create(r)
    name=f"{zfs.parent}/ws-{r.volume_id}"
    def retry(**changes):
        values=dict(geometry=r.geometry,workspace_id=r.workspace_id,uid=r.uid,gid=r.gid,writer_epoch=5)
        values.update(changes)
        return backend.attach(**values)
    with pytest.raises(ManagedVolumeBackendError):
        retry(writer_epoch=0)
    with pytest.raises(ManagedVolumeBackendError):
        retry(uid=r.uid+1)
    with pytest.raises(ManagedVolumeBackendError):
        retry(geometry=ManagedVolumeGeometry(32*MIB,2048))
    zfs.datasets[name]["org.tenon:initialized"]="1"
    with pytest.raises(ManagedVolumeBackendError):
        retry()
    assert backend.read_record(r.workspace_id).state=="quarantined"
    zfs.datasets[name]["org.tenon:initialized"]="0"
    zfs.snapshots.append(name+"@foreign")
    with pytest.raises(ManagedVolumeBackendError):
        retry()
    zfs.snapshots.clear()
    result=retry()
    assert result.volume_id==r.volume_id and result.workspace_id==r.workspace_id
    assert result.writer_epoch==5 and backend.read_record(r.workspace_id).state=="ready"
    assert zfs.datasets[name]["org.tenon:initialized"]=="1"
    backend.detach(r.workspace_id,writer_epoch=5)
