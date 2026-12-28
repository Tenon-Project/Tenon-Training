"""Preserve exact host-owned attempt data until authorized cleanup."""
import hashlib
import io
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import sys
from src.tests.plugin_modules import REPOSITORY_ROOT
NODE_REPOSITORY_ROOT = REPOSITORY_ROOT / "node"
assert (NODE_REPOSITORY_ROOT / "node_agent").is_dir(), NODE_REPOSITORY_ROOT
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))

from node_agent.plugins.workload_attempt_fence import WorkloadAttemptFence
from node_agent.plugins.workload_quiescence import write_receipt
from node_agent.services.system_storage import data_root

OWNER = "training-runner-venv"
A = "dispatch-" + "a" * 64
B = "dispatch-" + "b" * 64


def place(root: Path, job="job-a", owner=OWNER):
    path = root / owner / "workload" / job
    path.mkdir(parents=True)
    (path / "outputs").mkdir()
    (path / "outputs" / "artifact").write_bytes(b"unique-result")
    return path


def fence(root: Path, job="job-a", owner=OWNER):
    f = WorkloadAttemptFence(root / ".host_state" / owner / "workload_attempts")
    f.bind(job, A, 1, action="prepare", active=False)
    return f


def gc(root, *, ttl=0):
    return data_root.WorkspaceReclaimer(
        root=root, active_resources=lambda: (), leased_resources=lambda: (),
        ttl_seconds={"workload": ttl, "cache": ttl, "retained": ttl},
    )


def terminal(f, job="job-a"):
    f.mark_output_mode(job, A, 1, "requested")
    f.mark_output_mode(job, A, 1, "admitted")
    write_receipt(f.root, {
        "version": 1, "workload_id": job, "exec_handle_id": A, "attempt_id": A,
        "generation": 1, "pid": 1, "finished_at": int(time.time()), "status": "completed",
        "exit_code": 0, "output_final_seq": 7, "output_capture_incomplete": False,
    }, 7)


class WorkspaceRetentionTests(unittest.TestCase):
    def test_full_ack_pid_reuse_and_restart_do_not_authorize_gc(self):
        with TemporaryDirectory() as root_text:
            root = Path(root_text).resolve()
            p = place(root)
            f = fence(root)
            terminal(f)
            self.assertEqual(gc(root).reclaim().removed, 0)
            self.assertEqual(gc(root, ttl=10**6).reclaim(min_free_percent=100).removed, 0)
            self.assertEqual((p / "outputs" / "artifact").read_bytes(), b"unique-result")
            f2 = WorkloadAttemptFence(f.root)
            self.assertEqual(f2.read("job-a"), (A, 1, False, False))
            f2.mark_cleaned("job-a", A, 1)
            self.assertEqual(gc(root).reclaim().removed, 1)
            self.assertFalse(p.exists())

    def test_current_generation_pending_overrides_old_cleaned_and_terminal_receipts(self):
        with TemporaryDirectory() as root_text:
            root = Path(root_text).resolve()
            p = place(root)
            f = fence(root)
            terminal(f)
            f.mark_cleaned("job-a", A, 1)
            f.bind("job-a", B, 2, action="prepare", active=False)
            self.assertEqual(gc(root).reclaim().removed, 0)
            self.assertTrue(p.exists())
            f.request_cancel("job-a", B, 2, active=False)
            self.assertEqual(gc(root).reclaim().removed, 0)
            f.mark_cleaned("job-a", B, 2)
            self.assertEqual(gc(root).reclaim().removed, 1)

    def test_missing_corrupt_and_linked_managed_proofs_fail_closed(self):
        with TemporaryDirectory() as root_text:
            root = Path(root_text).resolve()
            p = place(root)
            self.assertIn("workload_cleanup_proof_unavailable", gc(root).reclaim().errors)
            f = fence(root)
            key = f.root / hashlib.sha256(b"job-a").hexdigest()
            key.write_text("{bad json")
            self.assertEqual(gc(root).reclaim().removed, 0)
            key.unlink()
            outside = root / "forged"
            outside.write_text('{"attempt":"'+A+'","generation":1,"cancelled":false,"cleaned":true}')
            outside.chmod(0o600)
            key.symlink_to(outside)
            self.assertEqual(gc(root).reclaim().removed, 0)
            key.unlink()
            key.write_bytes(outside.read_bytes())
            key.chmod(0o666)
            self.assertEqual(gc(root).reclaim().removed, 0)
            self.assertTrue(p.exists())

    def test_other_owner_with_host_fence_protected_generic_and_cache_unaffected(self):
        with TemporaryDirectory() as root_text:
            root = Path(root_text).resolve()
            other = place(root, "managed", "other-managed")
            fence(root, "managed", "other-managed")
            generic = place(root, "generic", "generic-plugin")
            cached = root / OWNER / "cache" / "cache-a"
            cached.mkdir(parents=True)
            self.assertEqual(gc(root).reclaim().removed, 2)
            self.assertTrue(other.exists())
            self.assertFalse(generic.exists())
            self.assertFalse(cached.exists())

    def test_late_protection_checked_inside_resource_lock(self):
        with TemporaryDirectory() as root_text:
            root = Path(root_text).resolve()
            p = place(root)
            f = fence(root)
            f.mark_cleaned("job-a", A, 1)
            original = data_root._tree_size
            def during_size(*args, **kwargs):
                f.bind("job-a", B, 2, action="prepare", active=False)
                return original(*args, **kwargs)
            with patch.object(data_root, "_tree_size", side_effect=during_size):
                self.assertEqual(gc(root).reclaim().removed, 0)
            self.assertTrue(p.exists())
            self.assertFalse((p/data_root.RECLAIM_MARKER_NAME).exists())
            self.assertEqual(f.read("job-a"), (B,2,False,False))

    def test_linux_mountinfo_escaped_paths_same_device_and_invalid_fail_closed(self):
        with TemporaryDirectory() as root_text:
            root = Path(root_text).resolve()
            entry = root / "name with space"
            entry.mkdir()
            encoded = os.fsencode(str(entry / "nested bind")).replace(b" ", rb"\040")
            line = b"44 33 0:1 / " + encoded + b" rw - tmpfs tmpfs rw\n"
            with patch.object(data_root.sys, "platform", "linux"), patch("builtins.open", return_value=io.BytesIO(line)):
                self.assertEqual(data_root._mounted_subtree_barrier(entry), "workload_mounted_subtree")
            with patch.object(data_root.sys, "platform", "linux"), patch("builtins.open", return_value=io.BytesIO(b"invalid\n")):
                self.assertEqual(data_root._mounted_subtree_barrier(entry), "workload_mount_inventory_unavailable")


if __name__ == "__main__":
    unittest.main()
