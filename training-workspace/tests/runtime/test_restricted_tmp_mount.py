"""Security and real Linux regression for restricted quota-backed /tmp."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from src.tests.plugin_modules import REPOSITORY_ROOT
from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError
from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout
from workspace_runtime_agent.restricted_tmp_mount import MountEntry, RestrictedWorkspaceTmp
from workspace_runtime_agent.zfs_dataset import ZfsDatasetManager, _dispatch
from workspace_runtime_agent.runtime import WorkspaceVolumeMount, RuntimePolicyError
from .test_zfs_dataset import record
from .test_agent_prepared_image_guard import command, compiler


@pytest.mark.parametrize("symlink_part", ["home", ".tenon-tools", "tmp"])
def test_host_source_never_follows_symlink_or_touches_target(tmp_path, symlink_part):
    layout = ManagedVolumeLayout.from_data_root(tmp_path / "data")
    rec = replace(record(), state="ready", writer_epoch=7)
    root = layout.mount_path(rec.workspace_id)
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    marker = outside / "keep"
    marker.write_text("retain")
    current = root
    for name in ("home", ".tenon-tools", "tmp"):
        current = current / name
        if name == symlink_part:
            current.symlink_to(outside, target_is_directory=True)
            break
        current.mkdir(mode=0o700)
    helper = RestrictedWorkspaceTmp(layout, descriptor_mount_id=lambda fd: 1)
    with pytest.raises(ManagedVolumeBackendError):
        helper.source_fd(rec, root, create=True)
    assert marker.read_text() == "retain"
    assert list(outside.iterdir()) == [marker]


def test_source_rejects_same_device_nested_mount_and_wrong_owner(tmp_path):
    layout = ManagedVolumeLayout.from_data_root(tmp_path / "data")
    rec = replace(record(), state="ready", writer_epoch=7)
    root = layout.mount_path(rec.workspace_id)
    home = root / "home"
    home.mkdir(parents=True, mode=0o700)
    scratch = home / ".tenon-tools"
    scratch.mkdir(mode=0o700)
    inode = scratch.stat().st_ino
    helper = RestrictedWorkspaceTmp(
        layout, descriptor_mount_id=lambda fd: 2 if os.fstat(fd).st_ino == inode else 1,
    )
    with pytest.raises(ManagedVolumeBackendError, match="crosses a mount boundary"):
        helper.source_fd(rec, root, create=True)
    with pytest.raises(ManagedVolumeBackendError, match="HOME ownership differs"):
        helper.source_fd(replace(rec, uid=rec.uid + 1), root, create=True)


def test_host_prepare_rpc_has_no_caller_path_or_mount_flags():
    rec = replace(record(), state="ready", writer_epoch=7)
    class FakeManager:
        def prepare_runtime_tmp(self, validated):
            assert validated == rec
            return Path("/trusted/mock")
    assert _dispatch(FakeManager(), {"action": "prepare_runtime_tmp", "record": rec.to_json()}) == "/trusted/mock"
    with pytest.raises(ManagedVolumeBackendError):
        _dispatch(FakeManager(), {"action": "prepare_runtime_tmp", "record": rec.to_json(),
                                 "path": "/etc", "mount_flags": "exec"})


def test_zfs_detach_foreign_mount_matcher_allows_only_verified_exact_alias(tmp_path):
    layout = ManagedVolumeLayout.from_data_root(tmp_path / "data")
    rec = record()
    dataset = "pool/workspace/ws-" + rec.volume_id
    manager = ZfsDatasetManager("pool/workspace", layout.data_root)
    path = layout.mount_path(rec.workspace_id)
    target = manager.runtime_tmp.target(rec)
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    info = proc / "1/mountinfo"
    ordinary = f"1 0 0:13 / {path} rw,nosuid,nodev - zfs {dataset} rw\n"
    exact = f"2 1 0:13 /home/.tenon-tools/tmp {target} rw,nosuid,nodev,noexec - zfs {dataset} rw"
    proof = MountEntry.parse(exact)
    info.write_text(ordinary + exact + "\n")
    manager._no_foreign_mounts(dataset, path, allow_expected=True, proc_root=proc, expected_tmp=proof)
    with pytest.raises(ManagedVolumeBackendError):
        manager._no_foreign_mounts(dataset, path, allow_expected=True, proc_root=proc)
    for wrong in (
        exact.replace(str(target), "/tmp"),
        exact.replace("noexec", "relatime"),
        exact.replace("/home/.tenon-tools/tmp", "/project"),
        exact.replace(str(target), str(target) + "-unexpected"),
    ):
        info.write_text(ordinary + exact + "\n" + wrong + "\n")
        with pytest.raises(ManagedVolumeBackendError):
            manager._no_foreign_mounts(dataset, path, allow_expected=True, proc_root=proc, expected_tmp=proof)
    with pytest.raises(ManagedVolumeBackendError):
        manager._no_foreign_mounts(
            dataset, path, allow_expected=True, proc_root=proc,
            expected_tmp=replace(proof, target="/tmp"),
        )


def test_docker_plan_replaces_only_tmpfs_tmp_and_rejects_arbitrary_bind():
    request = command()
    wid = request.spec.workspace_id
    mount = WorkspaceVolumeMount(wid, request.spec.volume.volume_ref, f"/srv/workspaces/{wid}", "", 7)
    baseline = compiler().compile(request, mount)
    alias = f"/srv/control/runtime-tmp/{wid}"
    bound = compiler().compile(request, replace(mount, runtime_tmp_path=alias))
    assert any(arg.startswith("/tmp:rw,noexec,nosuid,nodev") for arg in baseline.argv)
    assert not any(arg.startswith("/tmp:") for arg in bound.argv)
    assert f"type=bind,src={alias},dst=/tmp,bind-propagation=rprivate,bind-recursive=disabled" in bound.argv
    assert "SM_WORKSPACE_TMP_BIND=1" in bound.argv
    assert any(arg.startswith("/workspace/runtime:rw,noexec,nosuid,nodev") for arg in bound.argv)
    assert baseline.egress_proxy_argv == bound.egress_proxy_argv
    assert "--read-only" in bound.argv and "--cap-drop" in bound.argv and "no-new-privileges" in bound.argv
    for wrong in ("/tmp", f"/srv/workspaces/{wid}/home", f"{alias},readonly", f"{alias}-other"):
        with pytest.raises(RuntimePolicyError, match="tmp mount binding"):
            compiler().compile(request, replace(mount, runtime_tmp_path=wrong))
    with pytest.raises(RuntimePolicyError):
        compiler().compile(request, replace(mount, runtime_tmp_path=alias,
                                          docker_volume_name=f"sm-ws-volume-{wid}"))


def test_real_linux_atomic_tmp_bind_persists_large_file_and_recovers_rename(tmp_path):
    executable = shutil.which("docker")
    if not executable:
        pytest.skip("Docker unavailable")
    image = "python:3.11-slim"
    try:
        cached = subprocess.run([executable, "image", "inspect", image], capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        pytest.skip("Docker daemon unavailable")
    if cached.returncode:
        pytest.skip("Cached Python image unavailable")
    package = REPOSITORY_ROOT / "src/plugins/training/training-workspace/deploy/workspace-runtime-agent/package-zfs-helper.py"
    archive = tmp_path / "helper.tar.gz"
    subprocess.run([sys.executable, str(package), "--repo-root", str(REPOSITORY_ROOT), "--output", str(archive)],
                   check=True, capture_output=True, timeout=30)
    shell = r"""
set -eu
mkdir -p /test/code
tar -xzf - -C /test/code
PYTHONPATH=/test/code/lib python3 - <<'PY_TEST'
from dataclasses import replace
from pathlib import Path
from uuid import uuid4
import ctypes, json, os, stat, subprocess
from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeRecord, ManagedVolumeLayout
from workspace_runtime_agent.managed_volume_backend import ManagedVolumeBackendError
from workspace_runtime_agent.restricted_tmp_mount import (
    LinuxRestrictedMountOps, RestrictedWorkspaceTmp, read_mount, TMP_FLAGS,
)
layout = ManagedVolumeLayout.from_data_root(Path("/test/data"))
for path in (layout.data_root, layout.mount_root, layout.control_root):
    path.mkdir(mode=0o700)
wid, vid = str(uuid4()), str(uuid4())
record = ManagedVolumeRecord.from_json(dict(schema_version=2, format_version="managed-volume.v1",
    workspace_id=wid, volume_id=vid, image_name=f"{vid}.img", mount_name=wid,
    bytes_logical_limit=16*1024**2, inodes_logical_limit=4096, uid=1000, gid=1000,
    writer_epoch=7, loop_device="", read_only=False, state="ready", updated_at=1,
    storage_backend="zfs_dataset"))
root = layout.mount_path(wid)
root.mkdir()
subprocess.run(["mount", "-t", "tmpfs", "-o", "size=16m,nosuid,nodev,mode=0755", "tmpfs", str(root)], check=True)
home = root / "home"
home.mkdir(mode=0o700)
os.chown(home, 1000, 1000)
dataset = "test/pool/ws-" + vid
def fixture_reader(path):
    entry = read_mount(path)
    # Real Linux bind mount IDs, root path, options and inode stay unchanged.
    # Only identify the isolated tmpfs test filesystem as the ZFS fixture.
    return replace(entry, filesystem="zfs", source=dataset) if entry is not None else None
helper = RestrictedWorkspaceTmp(layout, mount_reader=fixture_reader)
target = helper.prepare(record, dataset, root)
src = home / ".tenon-tools/tmp"
assert read_mount(target).root == "/home/.tenon-tools/tmp"
assert TMP_FLAGS <= read_mount(target).options
assert os.stat(target).st_ino == os.stat(src).st_ino
receipt = target.with_suffix(".json")
assert receipt.stat().st_uid == 0 and stat.S_IMODE(receipt.stat().st_mode) == 0o600
mount_id = read_mount(target).mount_id
# Interrupted before receipt publication means no workspace has launched.
# A retry may adopt only the original exact restricted source, never stack.
receipt.unlink()
assert helper.existing(record, dataset, root).mount_id == mount_id
assert helper.prepare(record, dataset, root) == target
assert json.loads(receipt.read_text())["mount_id"] == mount_id
# Simulate the runtime bind into /tmp from the already restricted host mount.
# Detached clone preserves source flags while the shell runs non-root.
ops = LinuxRestrictedMountOps()
assert os.statvfs("/tmp").f_blocks * os.statvfs("/tmp").f_frsize == 1024**2
ops.detach(Path("/tmp"))
old = os.open(target, os.O_PATH|os.O_NOFOLLOW)
dest = os.open("/tmp", os.O_PATH|os.O_NOFOLLOW)
try:
    ops.attach(old,dest)
finally:
    os.close(old);os.close(dest)
assert TMP_FLAGS <= read_mount(Path("/tmp")).options
subprocess.run(["python3", "-c",
    "from pathlib import Path; import os; "
    "p=Path('/tmp/large'); p.write_bytes(b'x'*(2*1024**2+1)); "
    "p.chmod(0o755); assert os.getuid()==1000; assert p.stat().st_size>2*1024**2"],
    check=True, user=1000, group=1000)
assert (src/"large").stat().st_size == 2*1024**2+1
assert os.statvfs(root).f_blocks * os.statvfs(root).f_frsize == os.statvfs("/tmp").f_blocks * os.statvfs("/tmp").f_frsize
try:
    subprocess.run(["/tmp/large"], check=True, user=1000, group=1000)
except PermissionError:
    pass
else:
    raise AssertionError("restricted /tmp became executable")
ops.detach(Path("/tmp"))
# User-controlled path may be renamed after the authorized mount; receipt
# pins actual kernel mount id and inode, allowing stop without deleting data.
renamed = src.with_name("tmp-renamed")
os.rename(src, renamed)
restarted = RestrictedWorkspaceTmp(layout, mount_reader=fixture_reader)
assert restarted.existing(record, dataset, root).root.endswith("/tmp-renamed")
data = json.loads(receipt.read_text())
receipt.write_text(json.dumps({**data, "mount_id": data["mount_id"]+1}))
try:
    restarted.existing(record, dataset, root)
except ManagedVolumeBackendError:
    pass
else:
    raise AssertionError("mismatched mount receipt accepted")
receipt.write_text(json.dumps(data))
# Recover after Agent restart losing transient writer metadata; still exact
# volume and kernel mount ID, no force and no traversal of renamed directory.
restarted.detach(replace(record, writer_epoch=0, state="mounted"), dataset, root)
assert read_mount(target) is None and not target.exists() and not receipt.exists()
assert (renamed/"large").stat().st_size == 2*1024**2+1
subprocess.run(["umount", str(root)], check=True)
print("RESTRICTED_TMP_LINUX_REAL_OK")
PY_TEST
"""
    result = subprocess.run(
        [executable, "run", "--rm", "-i", "--pull=never", "--network=none", "--read-only",
         "--cap-drop=ALL", "--cap-add=SYS_ADMIN", "--cap-add=CHOWN", "--cap-add=SETUID",
         "--cap-add=SETGID", "--cap-add=DAC_OVERRIDE", "--security-opt", "no-new-privileges",
         "--security-opt", "seccomp=unconfined", "--memory=128m", "--pids-limit=64",
         "--tmpfs", "/test:rw,nosuid,nodev,size=32m", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=1m",
         "--entrypoint", "/bin/sh", image, "-ec", shell],
        input=archive.read_bytes(), capture_output=True, timeout=120,
    )
    assert result.returncode == 0, (result.stdout + result.stderr).decode(errors="replace")
    assert b"RESTRICTED_TMP_LINUX_REAL_OK" in result.stdout
