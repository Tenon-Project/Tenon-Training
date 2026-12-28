import asyncio
import os
import time
import sys
from types import SimpleNamespace
from src.tests.plugin_modules import REPOSITORY_ROOT
NODE_REPOSITORY_ROOT = REPOSITORY_ROOT / "node"
assert (NODE_REPOSITORY_ROOT / "node_agent").is_dir(), NODE_REPOSITORY_ROOT
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))

from node_agent.rpc.handlers.storage import build_context_storage_actions, _active_workload_ids

def test_durable_pending_and_unknown_managed_directories_block_relocation_after_restart(tmp_path):
    from node_agent.plugins.workload_attempt_fence import WorkloadAttemptFence
    from node_agent.plugins.workload_quiescence import write_receipt

    root = tmp_path / "runtime"
    root.mkdir()
    pending = root / "training-runner-venv" / "workload" / "pending-old"
    unknown = root / "training-runner-venv" / "workload" / "unknown-old"
    unrelated = root / "other" / "workload" / "old-unmanaged"
    for p in (pending, unknown, unrelated):
        p.mkdir(parents=True)
        past = time.time()-86400*10
        os.utime(p,(past,past))
    f = WorkloadAttemptFence(root / ".host_state" / "training-runner-venv" / "workload_attempts")
    handle="dispatch-"+"a"*64
    f.bind("pending-old",handle,1,action="prepare",active=False)
    write_receipt(f.root,{"version":1,"workload_id":"pending-old","exec_handle_id":handle,"attempt_id":handle,
        "generation":1,"pid":1,"finished_at":int(time.time()),"status":"completed","exit_code":0,
        "output_final_seq":1,"output_capture_incomplete":False},1)
    target=tmp_path/"new"
    ctx=SimpleNamespace(config_getter=lambda:{"plugin_runtime":{"data_root":str(root),
        "storage_drain_timeout_seconds":1},"safe":{"storage_config":True}})
    actions=build_context_storage_actions(ctx)
    active=_active_workload_ids(ctx,actions)
    assert "pending-old" in active and "unknown-old" in active and "old-unmanaged" not in active
    result=asyncio.run(actions.set_data_root({"request_id":"durable-pending", "data_root":str(target),"migrate_existing":True}))
    assert result["ok"] is False and not target.exists()
    f.mark_cleaned("pending-old", handle,1)
    assert "pending-old" not in _active_workload_ids(ctx,actions)
    assert "unknown-old" in _active_workload_ids(ctx,actions)
    unknown.rmdir()
    assert "unknown-old" not in _active_workload_ids(ctx,actions)
