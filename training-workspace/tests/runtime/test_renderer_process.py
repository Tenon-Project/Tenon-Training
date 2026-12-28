"""校验渲染器进程与监听端口的归属证明：cgroup、网络命名空间、可执行文件与父子关系。

以合成的 /proc 目录树模拟容器内进程，验证监听套接字必须由托管容器内、与
init 同网络命名空间、可执行文件受信任的进程持有；并验证容器内探针脚本可
独立编译、以同 uid 无 ptrace 方式执行，扩展宿主必须是服务端直接派生的进程。
"""

from pathlib import Path

from workspace_runtime_agent.renderer_process import verify_listener


def proc(path: Path, pid: int, container_id: str, start: int, *, port=8080, owned=True, executable="/usr/lib/code-server/lib/node", parent=None):
    """在临时目录下合成一个进程的 /proc 目录树（stat、cgroup、命名空间、exe、cmdline、监听套接字）。

    Args:
        path: 合成根目录。
        pid: 进程号。
        container_id: 该进程所属的容器 ID，写入 cgroup 路径。
        start: 进程启动时间（时钟节拍）。
        port: 该进程持有的监听端口。
        owned: 是否为该监听套接字持有描述符。
        executable: exe 符号链接指向的可执行文件路径。
        parent: 父进程号；缺省按测试约定推导。

    Returns:
        该进程的合成 /proc 根目录路径。
    """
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
    """验证只有真正持有监听套接字描述符的对端进程才通过校验，失去描述符即失败。"""
    cid = "a" * 64
    proc(tmp_path,101,cid,100)
    peer = proc(tmp_path,102,cid,200)
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path)==(102,200)
    (peer/"fd"/"3").unlink()
    assert verify_listener(container_id=cid,init_pid=101,peer_pid=102,port=8080,proc_root=tmp_path) is None

def test_wrong_cgroup_netns_executable_and_port_rejected(tmp_path):
    """验证容器不匹配、网络命名空间不同、可执行文件不受信任或端口不符均被拒绝。"""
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
    """验证命名空间身份回退路径无需 ptrace，且进程启动时间变化后身份立即失效。"""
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
    """验证渲染器校验用同 uid 的不可变容器内探针执行，且探针源码与参数长度受限。"""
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
    """验证入口脚本不是受信任 node entry 时拒绝，包装进程父进程不符时也拒绝。"""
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
    """验证扩展宿主必须是服务端进程直接派生的同容器进程，进程身份任一字段不符即拒绝。"""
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
