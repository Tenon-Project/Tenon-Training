from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path


async def exercise(root: Path) -> None:
    import psutil
    import pwd
    import grp
    from node_agent.plugins.runtime_port import NodePluginRuntimePort
    from node_agent.protocol.actions import register_plugin_actions, unregister_plugin_actions
    from node_agent.services.system_users import registry
    from node_agent.storage import initialize_storage

    initialize_storage()
    owner = "acceptance-" + uuid.uuid4().hex[:12]
    events = []

    class Websocket:
        async def websocket_send_json(self, payload):
            events.append(payload)

    register_plugin_actions(owner, tuple({
        "name": name, "direction": "node_to_panel", "protocol_version": 2, "channel": "command",
    } for name in ("output", "state")))
    port = NodePluginRuntimePort(
        plugin_id=owner, websocket=Websocket(), config_getter=lambda: {}, root=root / "runtime",
        permissions=("runtime.workspace", "runtime.process", "runtime.user.managed"),
        capabilities=("workspace", "process.exec", "process.managed", "process.isolation", "user.managed"),
    )
    keys = set()
    jobs = []

    async def launch(job, mode, *, timeout=30):
        jobs.append(job)
        key = "panel-user-a"
        keys.add(key)
        account = await port.ensure_temporary_user(key, quota_bytes=128 * 1024**2, acquire_ref=job)
        directory = Path(port.ensure_directory("workload", job, "workspace"))
        port.write_text("workload", job, "workspace/train.py", '''import json,os,subprocess,sys,time
from pathlib import Path
mode=sys.argv[1]
Path('outputs/identity.json').write_text(json.dumps({'uid':os.getuid(),'groups':os.getgroups()}))
if mode=='train':
    w=0.0
    for step in range(500):
        w-=0.01*sum(2*x*(w*x-3*x) for x in (1,2,3,4))/4
    assert abs(w-3)<0.0001
    Path('outputs/model.json').write_text(json.dumps({'weight':w}))
    Path(os.environ['HOME'],'cache-proof').write_text('persisted')
    print('REAL_TRAINING_COMPLETED',flush=True)
elif mode=='memory':
    time.sleep(0.5)
    allocation=bytearray(256*1024**2)
    raise AssertionError('memory limit was not enforced')
elif mode=='pids':
    children=[]
    for _ in range(64):
        try: children.append(subprocess.Popen(['/bin/sleep','300'],start_new_session=True).pid)
        except BlockingIOError: break
    else: raise AssertionError('process limit was not enforced')
    Path('outputs/pids.json').write_text(json.dumps(children))
    print('PROCESS_LIMIT_ENFORCED',flush=True)
else:
    child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(300)'],start_new_session=True)
    Path('outputs/child.pid').write_text(str(child.pid))
    while True: time.sleep(1)
''', mode=0o644)
        result = await port.start_process(
            workload_id=job, argv=(sys.executable, str(directory / "train.py"), mode), cwd="workspace",
            env={"HOME": account["home_path"], "TMPDIR": str(directory / "tmp")}, timeout_seconds=timeout,
            output_action="output", state_action="state", event_context={"job_id": job},
            isolation={"mode": "restricted", "run_as_user": "runner", "cpu_limit_percent": 50,
                "memory_limit_mb": 128, "pids_limit": 32, "disk_limit_mb": 128,
                "env_allowlist": ["HOME", "TMPDIR"], "platform_group": account["group_name"],
                "allow_insecure_fallback": False}, writable_directories=("outputs", "tmp"),
        )
        return result["pid"], directory, account

    async def terminal(pid, *, timeout=35):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = await port.probe_process(jobs[-1], pid)
            if result["status"] != "running":
                return result
            await asyncio.sleep(0.1)
        raise AssertionError("process did not reach a terminal state")

    async def cleanup(job):
        await port.cleanup_workload(job, ("workspace/outputs",))
        await port.release_temporary_user("panel-user-a", ref=job)
        await port.release_temporary_user("panel-user-a", ref=job)

    try:
        pid, directory, account = await launch("training-" + uuid.uuid4().hex[:8], "train")
        result = await terminal(pid)
        assert result["status"] == "completed", (result, events[-5:])
        identity = json.loads((directory / "outputs/identity.json").read_text())
        assert identity["uid"] == pwd.getpwnam(port._workload_username(jobs[-1])).pw_uid != 0
        assert grp.getgrnam(account["group_name"]).gr_gid in identity["groups"]
        assert (Path(account["home_path"]) / "cache-proof").read_text() == "persisted"
        await cleanup(jobs[-1])
        model = port.read_json("retained", jobs[-1], "workspace/outputs/model.json")
        assert abs(model["weight"] - 3) < 0.0001
        print("PASS real isolated CPU training, platform-group cache, model retention and idempotent release", flush=True)

        if sys.platform.startswith("linux"):
            for mode in ("memory", "pids"):
                job = mode + "-" + uuid.uuid4().hex[:8]
                pid, directory, _ = await launch(job, mode)
                result = await terminal(pid)
                if mode == "memory":
                    assert result["status"] == "failed", result
                    assert result["exit_code"] not in (None, 0), result
                else:
                    assert result["status"] == "completed", (result, events[-5:])
                    children = json.loads((directory / "outputs/pids.json").read_text())
                    assert 0 < len(children) < 32, children
                    assert all(not psutil.pid_exists(target) or psutil.Process(target).status() == psutil.STATUS_ZOMBIE for target in children)
                await cleanup(job)
                print(f"PASS actual cgroup {mode} exhaustion and descendant cleanup", flush=True)

        for operation in ("cancel", "timeout", "close"):
            job = operation + "-" + uuid.uuid4().hex[:8]
            pid, directory, _ = await launch(job, "sleep", timeout=3 if operation == "timeout" else 30)
            deadline = time.monotonic() + 10
            marker = directory / "outputs/child.pid"
            while not marker.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            child_pid = int(marker.read_text())
            unit = port._processes[pid].systemd_unit
            if unit:
                import subprocess
                limits = subprocess.check_output(("systemctl", "show", unit, "-p", "MemoryMax", "-p", "TasksMax", "-p", "CPUQuotaPerSecUSec"), text=True)
                assert "MemoryMax=134217728" in limits and "TasksMax=32" in limits and "500ms" in limits, limits
            if operation == "cancel":
                await port.signal_process(job, pid, "TERM")
                await terminal(pid)
            elif operation == "timeout":
                result = await terminal(pid)
                assert result["status"] == "timeout", result
                assert any(event.get("data", {}).get("status") == "timeout" for event in events), events[-5:]
            else:
                await port.close()
            for target in (pid, child_pid):
                assert not psutil.pid_exists(target) or psutil.Process(target).status() == psutil.STATUS_ZOMBIE, target
            await cleanup(job)
            print(f"PASS {operation}: real PID and detached child terminated; quota/workspace/account cleaned", flush=True)

        assert all(not row.active_refs for row in registry.list_records(owner_plugin_id=owner))
    finally:
        await port.close()
        for job in jobs:
            await port.cleanup_workload(job)
            await port.release_temporary_user("panel-user-a", ref=job)
        for key in keys:
            port._system_users.cleanup_temporary_user(owner_plugin_id=owner, external_key=key, force=True)
        assert registry.list_records(owner_plugin_id=owner) == []
        unregister_plugin_actions(owner)


def main():
    assert os.geteuid() == 0, "root required for actual account isolation"
    assert os.environ.get("TENON_ACCEPTANCE_ROOT") == "1"
    assert sys.platform == "darwin" or os.environ.get("TENON_ACCEPTANCE_CONTAINER") == "1"
    sys.path.insert(0, os.environ.get("TENON_ACCEPTANCE_NODE_ROOT") or str(next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file()) / "node"))
    parent = "/private/var/tmp" if sys.platform == "darwin" else "/data"
    with tempfile.TemporaryDirectory(prefix="sm-native-acceptance-", dir=parent) as directory:
        root = Path(directory)
        root.chmod(0o755)
        os.chdir(root)
        asyncio.run(exercise(root))
    print("SYSTEM-USERS-RUNTIME-ACCEPTANCE-PASSED", flush=True)


if __name__ == "__main__":
    main()
