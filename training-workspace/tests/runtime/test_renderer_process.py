from pathlib import Path

from workspace_runtime_agent.renderer_process import verify_listener


def proc(path: Path, pid: int, container_id: str, start: int, *, port=8080, owned=True, executable="/usr/lib/code-server/lib/node", parent=None):
    root = path / str(pid)
    (root / "ns").mkdir(parents=True)
    (root / "net").mkdir()
    (root / "fd").mkdir()
    (root / "stat").write_text(f"{pid} (test process) S {parent or (1 if pid == 101 else 101)} " + " ".join(["0"] * 17) + f" {start} 0")
    (root / "cgroup").write_text(f"0::/docker/{container_id}\n")
    (root / "ns" / "net").symlink_to("net:[123]")
    (root / "exe").symlink_to(executable)
    (root / "cmdline").write_bytes(b"/usr/lib/code-server/lib/node\x00/usr/lib/code-server/out/node/entry\x00")
    (root / "net" / "tcp").write_text("header\n" + f"0: 00000000:{port:04X} 00000000:0000 0A 0000:0000 00:0000 0000 1000 0 12345\n")
    if owned:
        (root / "fd" / "3").symlink_to("socket:[12345]")
    return root


def test_renderer_server_must_own_exact_managed_container_listener(tmp_path):
    cid = "a" * 64
    proc(tmp_path,101,cid,100)
    peer = proc(tmp_path,102,cid,200)
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path)==(102,200)
    (peer/"fd"/"3").unlink()
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None

def test_wrong_cgroup_netns_executable_and_port_rejected(tmp_path):
    cid="a"*64
    proc(tmp_path,101,cid,100)
    peer=proc(tmp_path,102,"b"*64,200)
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None
    (peer/"cgroup").write_text(f"0::/docker/{cid}\n")
    (peer/"ns"/"net").unlink();(peer/"ns"/"net").symlink_to("net:[456]")
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None
    (peer/"ns"/"net").unlink();(peer/"ns"/"net").symlink_to("net:[123]")
    (peer/"exe").unlink();(peer/"exe").symlink_to("/bin/sh")
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None
    (peer/"exe").unlink();(peer/"exe").symlink_to("/usr/lib/code-server/lib/node")
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8081,proc_root=tmp_path) is None


def test_namespace_identity_falls_back_without_ptrace_and_rechecks_starttime(tmp_path):
    from workspace_runtime_agent.renderer_process import namespace_identity, container_listener_source
    cid="a"*64
    init=proc(tmp_path,101,cid,100)
    peer=proc(tmp_path,102,cid,200)
    (init/"status").write_text("Name:\tcontainer-init\nNSpid:\t101\t1\n")
    (peer/"status").write_text("Name:\tcode-server\nNSpid:\t102\t2\n")
    assert namespace_identity(container_id=cid,init_pid=101,peer_pid=102,proc_root=tmp_path)==(1,2,200)
    compile(container_listener_source(), "<trusted-runtime-probe>", "exec")
    (peer/"status").write_text("Name:\tcode-server\nNSpid:\t103\t2\n")
    assert namespace_identity(container_id=cid,init_pid=101,peer_pid=102,proc_root=tmp_path) is None


import pytest


@pytest.mark.asyncio
async def test_renderer_verification_uses_same_uid_immutable_container_probe_without_ptrace(monkeypatch):
    from dataclasses import replace
    from workspace_runtime_agent import adapters
    from workspace_runtime_agent.runtime import RuntimeObservation
    from workspace_runtime_agent.state import AgentRuntimeRecord
    cid="a"*64
    record=AgentRuntimeRecord("workspace",7,"lease",3,"b"*64,"runtime","running",cid,7,123,"node_local",100)
    observation=RuntimeObservation(
        workspace_id=record.workspace_id,container_id=cid,runtime_id=record.runtime_id,
        fencing_epoch=7,placement_version=3,spec_sha256=record.spec_sha256,
        healthy=True,managed=True,container_port=8080,
    )
    adapter=adapters.DockerRuntimeAdapter(runtime_executable="/usr/bin/docker",network_prefix="fixture")
    calls=[]
    async def inspect(_workspace): return observation
    async def checked(argv,*,action,input_bytes=None):
        calls.append((tuple(argv),input_bytes))
        if argv[1]=="inspect":return adapters.CommandResult(0,"101","")
        return adapters.CommandResult(0,"[2, 200]","")
    monkeypatch.setattr(adapter,"inspect_workspace",inspect)
    monkeypatch.setattr(adapter,"_checked",checked)
    monkeypatch.setattr(adapters,"verify_listener",lambda **_:None)
    monkeypatch.setattr(adapters,"namespace_identity",lambda **_:(1,2,200))
    assert await adapter.verify_renderer_server(record,102,1000,1000)==(102,200)
    assert calls[0][1] is None
    argv, source = calls[1]
    assert argv[:7]==("/usr/bin/docker","exec","-i","--user","1000:1000","--workdir","/")
    assert argv[-9:]==(cid,"/usr/bin/python3","-I","-S","-",cid,"1","2","8080")
    assert source == adapters.container_listener_source().encode("utf-8")
    assert all(len(arg) < 256 for arg in argv)
    monkeypatch.setattr(adapters,"namespace_identity",lambda **_:None)
    assert await adapter.verify_renderer_server(record,102,1000,1000) is None
    observation=replace(observation,placement_version=4)
    assert await adapter.verify_renderer_server(record,102,1000,1000) is None


def test_renderer_authority_rejects_other_node_script_and_wrong_wrapper(tmp_path):
    cid="a"*64
    proc(tmp_path,101,cid,100)
    peer=proc(tmp_path,102,cid,200)
    (peer/"cmdline").write_bytes(b"/usr/lib/code-server/lib/node\x00/workspace/project/user.js\x00")
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None
    (peer/"cmdline").write_bytes(b"/usr/lib/code-server/lib/node\x00/usr/lib/code-server/out/node/entry\x00")
    wrapper=proc(tmp_path,103,cid,150,parent=101)
    (peer/"stat").write_text("102 (test process) S 103 " + " ".join(["0"]*17) + " 200 0")
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path)==(102,200)
    (wrapper/"stat").write_text("103 (test process) S 999 " + " ".join(["0"]*17) + " 150 0")
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None


def test_extension_peer_must_be_exact_server_forked_container_process(tmp_path):
    from workspace_runtime_agent.renderer_process import verify_extension_peer
    cid="a"*64
    server=proc(tmp_path,102,cid,200,parent=101)
    peer=proc(tmp_path,103,cid,300,parent=102)
    (peer/"status").write_text("Name:\textension-host\nNSpid:\t103\t3\n")
    assert verify_extension_peer(server_identity=(102,200),peer_pid=103,expected_process=(3,300),proc_root=tmp_path)
    assert not verify_extension_peer(server_identity=(102,200),peer_pid=103,expected_process=(4,300),proc_root=tmp_path)
    assert not verify_extension_peer(server_identity=(102,201),peer_pid=103,expected_process=(3,300),proc_root=tmp_path)
    assert not verify_extension_peer(server_identity=(102,200),peer_pid=103,expected_process=(3,301),proc_root=tmp_path)
    (peer/"stat").write_text("103 (user process) S 101 " + " ".join(["0"]*17) + " 300 0")
    assert not verify_extension_peer(server_identity=(102,200),peer_pid=103,expected_process=(3,300),proc_root=tmp_path)
